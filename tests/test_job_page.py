"""One link per job (#198), from its first comment to its record: what the page behind it says while the job
waits, prepares, runs and ends, what the statuses link, who may see it, and what a restart leaves of it.
The pages are read through the real HTTP handler. Everything a code host is part of runs against both."""

import html as html_mod
import http.client
import json
import logging
import re
import threading
import time

import pytest
from test_catchup import applied, plan_with_deferred
from test_live import parse_sse
from test_restart import UNSAVED_STATUS, Killed, Restartable, disk_full
from test_service import NOW, clean_run, count_credentials, failed_run

from ferry import audit, render
from ferry.live import LiveHub, TooMany
from ferry.locks import SQLiteLocks, new_lock
from ferry.service import NO_RESULT, PAGE_LOST, BoundedHTTPServer, make_audit_handler
from ferry.state import SQLiteState

BASE = "https://ferry.example/audit"
JOB_LINK = re.compile(re.escape(BASE) + r"/runs/job/([0-9A-Z]{26})")
RUN_LINK = re.compile(re.escape(BASE) + r"/runs/([0-9A-Z]{26})")
AUTH = {"X-Authentik-Username": "bob"}


class Watched(Restartable):
    """A change, ferry with audit pages and statuses on, and somebody who follows its links."""

    def __init__(self, kind, repo, tmp_path, pages=True, **kw):
        super().__init__(kind, repo, tmp_path, **kw)
        self.api = self.w.gl if self.gitlab else self.w.gh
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
        """(status, html) of a job's page; ("run", the run's own address) while it shows a run, live or recorded."""
        status, _, r = self.get(f"/runs/job/{pid}", headers)
        html = r.read().decode()
        run = re.search(r'<main id=main data-run="(\w+)"', html)
        return ("run", f"/audit/runs/{run[1]}") if status == 200 and run else (status, html)

    def text(self, pid):
        """What a reader sees of a job's page."""
        status, html = self.page(pid)
        assert status == 200, (status, html)
        return self.seen(html)

    @staticmethod
    def seen(html):
        html = html.split("<body>")[1].split("<details id=details>")
        text = re.sub(r"</?code>|<[^>]+>", lambda m: "" if "code" in m[0] else " ", html[0] + html[1].split("</details>", 1)[1])
        return " ".join(html_mod.unescape(text).split())

    def turn(self):
        """One turn of the worker, when it is time to ask again. No job comes in."""
        now = self.svc.clock() + self.svc.REREAD_SECONDS + 1
        self.svc.clock = lambda: now
        self.svc.jobs.put(None)
        self.svc.worker(threading.Event())

    def link(self, n=-1):
        """The job's page that comment `n` links to."""
        return JOB_LINK.search(self.said[n]["body"]).group(1)

    def linked_statuses(self):
        return [(s.get("context") or s["name"], s["state"], s.get("target_url")) for s in self.posted]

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

    def restart(self, recover=True):
        """A new service on the same files, and the same code host."""
        s = self.svc
        self.w.locks = SQLiteLocks(self.db)
        if s.audit is None:  # pages=False
            return super().restart(recover)
        s.audit.store.close()
        self.svc = self.w.svc = type(s)(
            settings=s.settings, vcs=s.vcs, locks=self.w.locks, workspace=s.workspace, secret=s.secret,
            runner_factory=s.runner_factory, clock=s.clock, state=SQLiteState(self.db))
        self.svc.live.heartbeat, self.svc.live.gap = 0.05, 0
        if recover:
            self.svc.recover_acks()
            self.svc.live.recover()
        self.serve()

    def agree(self, pid, *words):
        """The page of an ended job says what its comments and its statuses say. `words` stand on it too."""
        where = self.page(pid)
        page = where[1] if where[0] == "run" else self.text(pid)
        html = where[1]
        said = [b for b in self.bodies() if f"/runs/job/{pid}" in b]
        for body in said:  # what a restart or a stop told the change, word for word
            note = body.split("\n\n", 1)[1].split("Details: ")[0]
            assert "queued" not in body.splitlines()[0] and "running" not in body.splitlines()[0]
            if " not run\n\n" in body and "ferry stops" in note:  # a line for each inventory there
                note = note.split(", and ferry stops")[0]
            if "in the comment below" not in note:
                assert plain(note) in page, (note, page)
        number = self.svc.live.job(pid).state["job"]
        for body in self.bodies():
            marker = render.trusted_marker(body, self.svc.marker_key())
            if marker and marker[1].get("job") == number:
                assert f'/audit/runs/{marker[1]["audit"]["id"]}' in html
        for word in words:
            assert word in page, (word, page)
        for name, s in self.host.held.items():
            assert pid not in (s["target_url"] or "") or s["description"] not in ("queued", "running"), (name, s)
        last = {}
        for name, state, url in self.linked_statuses():
            last[name] = (state, url)
        for name, (state, url) in last.items():
            rid = url.rsplit("/", 1)[1]
            if url == f"{BASE}/runs/{rid}" and state == "success":
                assert "✅" in self.svc.audit.store.verdict(rid) or "clean" in self.svc.audit.store.verdict(rid)
        return page

    def ended(self, pid):
        return self.svc.live.job(pid).ended is not None


class Reader:
    """A browser that opens a job's link and stays: it goes where it is sent, and asks that address again at
    every change, as live.js does (`location`)."""

    def __init__(self, w, pid):
        self.w, self.at = w, f"/runs/job/{pid}"
        self.look()

    def look(self):
        for _ in range(5):
            status, head, r = self.w.get(self.at)
            self.html = r.read().decode()
            if status != 302:
                break
            self.at = head["Location"].removeprefix("/audit")
        assert status == 200, (self.at, status)
        return self.w.seen(self.html)

    def click(self, text):
        self.at = re.search(rf'<a href="/audit([^"]+)">{text}</a>', self.html)[1]
        return self.look()

    def shows_run(self):
        run = re.search(r'<main id=main data-run="(\w+)"', self.html)
        return run and run[1]

    def stream(self, job=False):
        """The events that live.js reads next: the run's while one is in view, then (`job`) the job's."""
        main = dict(re.findall(r'data-(\w+)="([^"]*)"', self.html.split("<main ")[1].split(">")[0]))
        path = f"/runs/{main['run']}" if "run" in main and not job else f"/runs/job/{main['job']}"
        status, _, r = self.w.get(f"{path}/events?after={0 if job else main['seq']}")
        assert status == 200
        return parse_sse(r.read().decode())


def plain(text):
    return " ".join(re.sub(r"[`*]|^- ", "", text, flags=re.M).split())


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


# ---- the link ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_one_link_from_the_first_comment_to_the_record(watched, action):
    w = watched()
    if action == "apply":
        w.say("/ferry plan")
        w.one()
        w.approve()
    w.posted.clear()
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
    assert status == "run"
    rid = where.rsplit("/", 1)[1]
    assert where == f"/audit/runs/{rid}"
    assert w.page(pid) == ("run", where)  # and it stays there: that is the record now
    assert w.svc.audit.store.get(rid).intact
    assert RUN_LINK.findall(w.said[-1]["body"])[0] == rid and not JOB_LINK.search(w.said[-1]["body"])
    # as before #198: one comment, edited when the job starts, when the run starts, and with the result
    new, edits = w.comment_calls()
    assert (new - before, edits - edited) == (1, 3)
    job, record = f"{BASE}/runs/job/{pid}", f"{BASE}/runs/{rid}"
    for name, state, url in w.linked_statuses():
        assert url == (record if state in ("success", "failure", "failed") else job), (name, state)
    # GitLab keeps the status of the plan while an apply waits (#212)
    assert {s for _, s, _ in w.linked_statuses()} >= ({"success"} if (w.gitlab and action == "apply") else {"pending", "success"})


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
    [live1], [first, live2] = (re.findall(r'href="/audit/runs/(?:job/[0-9A-Z]{26}/)?([0-9A-Z]{26})"', h) for h in (h1, h2))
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
    said, _, link = w.said[-1]["body"].split("not run\n\n")[1].partition("\n\n")
    assert link == f"Details: {BASE}/runs/job/{pid}"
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
    assert w.page(done) == ("run", f"/audit/runs/{RUN_LINK.search(record).group(1)}")
    assert "⚠️ Interrupted" in w.text(cut) and "may have stopped part-way" in w.text(cut)
    assert "Nothing ran: comment /ferry plan to run it" in w.text(queued) and "queued 08:00:00 UTC" in w.text(queued)
    for pid, n in ((cut, 1), (queued, 2)):
        body = w.said[n]["body"]
        assert "stopped" in body and f"Details: {BASE}/runs/job/{pid}" in body
        status, _, r = w.get(f"/runs/job/{pid}/events?after=3")  # a browser that was following it
        events = parse_sse(r.read().decode())
        assert status == 200 and events[-1][1] == "end" and "Interrupted" in events[0][2]
        w.agree(pid)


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
    w.agree(pid, "Interrupted", "locked by an operator run", "may have stopped part-way")


@pytest.mark.parametrize("row", ["error", None])
def test_a_page_no_unfinished_job_names_is_closed_too(watched, row):
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    if row:
        w.svc.state.update_job(1, {"result": row})
    else:  # the state file was lost
        w.db.unlink()
    w.restart()
    assert ("Error" if row else "Interrupted") in w.text(pid)
    assert (PAGE_LOST if row else "ferry restarted before this job finished") in w.text(pid)


def test_another_jobs_page_is_never_taken_for_this_one(watched):
    """The state file was lost, and job numbers start again: job 1 is another job now."""
    w = watched()
    w.say("/ferry plan")
    old = w.link()
    w.one()
    state = w.svc.audit.store.live_job_get(old)
    w.svc.state.open_job({"action": "apply", "pr": 1, "sha": w.w.sha[:12]})
    from ferry.service import Job
    sha = w.w.sha[:12]
    for job in (Job("apply", 1, sha, id=1, opened=NOW), Job("plan", 2, sha, id=1, opened=NOW),
                Job("plan", 1, "f" * 12, id=1, opened=NOW), Job("plan", 1, sha, id=1, opened=NOW + 1)):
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


# ---- the page, the comment and the statuses after a kill (#194, #197) ------------------------------------

def dies_in_run(w, n=1):
    """ferry is killed in the nth run from now."""
    runs = []

    def look():
        runs.append(1)
        if len(runs) == n:
            raise Killed
    w.on_run(look)
    with pytest.raises(Killed):
        w.one()


def failure(w):
    return "failed" if w.gitlab else "failure"


@pytest.mark.parametrize("where", ["_settle", "_plan_status", "_apply_status", "_end_page", "the row"])
@pytest.mark.parametrize("two", [False, True])
def test_a_result_found_again(watched, monkeypatch, two, where):
    """Killed after the job's last result is out: the link leads where it does after a normal end."""
    w = watched(two=two)
    action = "apply" if where == "_apply_status" else "plan"
    if action == "apply":
        w.planned()
    w.say(f"/ferry {action}")
    pid, last = w.link(), "prod" if two else "homelab"
    if where == "the row":
        w.killed_before_the_row_closes(monkeypatch)
    else:
        real = getattr(w.svc, where)

        def die(*a):
            if where == "_end_page" or last in a:
                raise Killed
            real(*a)
        monkeypatch.setattr(w.svc, where, die)
        with pytest.raises(Killed):
            w.one()
    before = w.bodies()
    w.restart()
    page = w.agree(pid)
    result = RUN_LINK.search(w.said[-1]["body"]).group(1)
    assert w.bodies() == before and w.ended(pid) and w.svc._current is None
    if two:
        assert "✅ Done" in page and "◌" not in page and "no record" not in page
    else:
        assert w.page(pid) == ("run", f"/audit/runs/{result}")
    assert [(s, u) for n, s, u in w.linked_statuses() if n == f"ferry/{action}: {last}"][-1] == (
        "success", f"{BASE}/runs/{result}")


def test_a_plan_that_reached_no_host_found_again(watched, monkeypatch):
    w = watched()
    for key in [k for k in w.api.routes if k[1].endswith(("/pulls/1/files", "/merge_requests/1/diffs"))]:
        w.api.routes[key] = [{"old_path": "README.md", "new_path": "README.md", "filename": "README.md"}]
    w.say("/ferry plan")
    pid = w.link()
    w.killed_at(monkeypatch, w.svc, "_settle")
    w.restart()
    assert "☑️ Nothing to plan" in w.text(pid) and "no host is affected by this change" in w.text(pid)


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_may_have_stopped_part_way(watched, action):
    w = watched(two=True)
    if action == "apply":
        w.planned()
    w.say(f"/ferry {action}")
    pid = w.link()
    dies_in_run(w, 2)
    w.restart()
    page = w.agree(pid, "⚠️ Interrupted", "stand: homelab", "may have stopped part-way", "prod ⚠️ no record")
    assert "not run" not in page  # nobody knows that


@pytest.mark.parametrize("where", [None, "_not_run_body", "_apply_status", "the row"])
def test_inventories_that_didnt_run(watched, monkeypatch, where):
    w = watched(two=True, runs=[clean_run(), clean_run(), failed_run()])
    w.planned()
    w.say("/ferry apply")
    pid = w.link()
    if where is None:
        w.one()
    elif where == "the row":
        w.killed_before_the_row_closes(monkeypatch)
    else:
        w.killed_at(monkeypatch, w.svc, where)
    w.restart()
    w.agree(pid, "❌ Failed", "prod ⏭️ not run homelab didn't apply cleanly")
    assert "`homelab` didn't apply cleanly" in w.bodies()[-1]
    assert w.linked_statuses()[-1][2] == f"{BASE}/runs/job/{pid}"


@pytest.mark.parametrize("two", [False, True])
@pytest.mark.parametrize("where", [None, "_settle", "_apply_status", "_end_page", "the row"])
def test_applied_but_not_all_of_it_was_saved(watched, monkeypatch, where, two):
    w = watched(two=two, runs=[clean_run(), clean_run(), applied("ntp-1")] if two else
                [plan_with_deferred(), applied("ntp-1")])
    w.planned()
    w.say("/ferry apply")
    pid = w.link()
    with monkeypatch.context() as m:
        m.setattr(w.svc.state, "applied_put", disk_full)
        if where is None:
            assert w.one()["result"] == "error"
        elif where == "the row":
            w.killed_before_the_row_closes(m)
        else:
            w.killed_at(m, w.svc, where)
    if where is None:
        w.agree(pid, "Not saved.")
    w.restart()
    page = w.agree(pid, "⚠️ Not all of it was saved", "Not saved. Ansible ran, but ferry couldn't write",
                   "comment /ferry apply homelab again")
    assert "took" not in page or where in (None, "the row")
    if two:
        assert "prod ⏭️ not run homelab was applied, but ferry couldn't save all of it" in page
        assert "homelab ⚠️ applied, but not all of it was saved" in page
    else:
        assert "printer-1" in page
    # The status is red, and the record is green: it leads to the page that says why.
    name = "name" if w.gitlab else "context"
    [last] = [p for p in w.posted if p[name] == "ferry/apply: homelab"][-1:]
    assert (last["state"], last["description"], last["target_url"]) == (
        failure(w), UNSAVED_STATUS, f"{BASE}/runs/job/{pid}")


def test_who_follows_an_apply_that_wasnt_saved_stays_on_the_jobs_page(watched, monkeypatch):
    """The record is there before ferry knows whether it can save the rest: the link waits for that."""
    w = watched(runs=[plan_with_deferred(), applied("ntp-1")])
    w.planned()
    w.say("/ferry apply")
    pid, seen = w.link(), []

    def full(*a):
        seen.append((w.page(pid)[0], w.text(pid)))
        disk_full()
    monkeypatch.setattr(w.svc.state, "applied_put", full)
    w.one()
    assert seen[0][0] == 200 and "⏳ Finishing" in seen[0][1] and "ferry posts the result" in seen[0][1]
    w.agree(pid, "Not saved.")


@pytest.mark.parametrize("action", ["plan", "apply"])
@pytest.mark.parametrize("audit_too", [False, True])
def test_a_job_that_couldnt_be_saved_and_so_didnt_start(watched, monkeypatch, action, audit_too):
    w = watched()
    if action == "apply":
        w.planned()
    w.svc._inventories = ("homelab",)
    w.say(f"/ferry {action}")
    pid = w.link()
    with monkeypatch.context() as m:
        m.setattr(w.svc.state, "update_job", disk_full)
        if audit_too:  # the same full disk
            m.setattr(w.svc.audit.store, "live_job_save", disk_full)
        assert w.one()["result"] == "error"
    for _ in range(2):
        page = w.text(pid)
        assert "❌ Error" in page and "took" not in page
        assert w.linked_statuses()[-1][1:] == ("failed" if w.gitlab else "error", f"{BASE}/runs/job/{pid}")
        before = w.bodies()
        if "Nothing ran against the hosts" in page:
            assert plain(before[-1].split("not run\n\n")[1].split("\n\nDetails: ")[0]) in page and "It never started" in page
        else:
            assert audit_too and PAGE_LOST in page
        w.restart()
        assert w.bodies() == before and w.ended(pid)


def test_a_job_whose_row_came_late_is_found_by_it(watched, monkeypatch):
    w = watched()
    now = [NOW]
    w.svc.clock = w.svc.live.clock = lambda: now[0]
    with monkeypatch.context() as m:
        m.setattr(w.svc.state, "open_job", disk_full)
        w.say("/ferry plan")
    pid = w.link()
    now[0] += 5
    dies_in_run(w)
    w.restart()
    w.agree(pid, "⚠️ Interrupted", "may have stopped part-way", "started 08:00:05 UTC")


@pytest.mark.parametrize("killed", [False, True])
def test_the_first_automatic_plan_into_a_configured_branch(watched, repo, killed):
    """Its page opens when ferry.yaml takes the branch: with a number, and as a job that runs."""
    (repo / "ferry.yaml").write_text("base_branches: [release]\n" + (repo / "ferry.yaml").read_text())
    w = watched()
    setattr(w.w, "target" if w.gitlab else "base", "release")
    w.push_event()
    assert not w.said
    real, seen = w.svc.workspace.pull_request, []

    def checkout(*a):
        seen.append(w.text(w.linked_statuses()[0][2].rsplit("/", 1)[1]))
        return real(*a)
    w.svc.workspace.pull_request = checkout
    if killed:
        dies_in_run(w)
    else:
        assert w.one()["ok"]
    w.svc.workspace.pull_request = real
    assert "⚙️ Preparing" in seen[0]
    pid = w.linked_statuses()[0][2].rsplit("/", 1)[1]
    w.restart()
    w.agree(pid, *(["⚠️ Interrupted", "may have stopped part-way"] if killed else []))
    assert killed or w.page(pid)[0] == "run"


# ---- who follows a job from its first link sees how the *job* ends, not only its run ------------------------

def not_saved(w, monkeypatch, two=False):
    """An apply is queued of which not everything will be saved. Its page."""
    w.planned()
    w.say("/ferry apply")
    monkeypatch.setattr(w.svc.state, "applied_put", disk_full)
    return w.link()


def deferring(two):
    return [clean_run(), clean_run(), applied("ntp-1")] if two else [plan_with_deferred(), applied("ntp-1")]


NOT_SAVED = ("Not all of it was saved", "Not saved. Ansible ran, but ferry couldn't write", "comment /ferry apply homelab again")


@pytest.mark.parametrize("two", [False, True])
@pytest.mark.parametrize("opened", ["before", "during", "after"])
def test_a_reader_of_an_apply_that_wasnt_saved(watched, monkeypatch, opened, two):
    w = watched(two=two, runs=deferring(two))
    pid = not_saved(w, monkeypatch)
    readers = [Reader(w, pid)] if opened == "before" else []

    def look():
        if opened == "during":
            readers.append(Reader(w, pid))
        for r in readers:
            r.look()
            if two:
                assert "homelab ▶ Applying since" in w.seen(r.html)
                r.click("follow the run")
                assert f'<a href="/audit/runs/job/{pid}">ferry apply: 2 inventories</a>' in r.html
            assert r.shows_run() and "Applying" in w.seen(r.html)
    w.on_run(look)
    assert w.one()["result"] == "error"
    for r in readers or [Reader(w, pid)]:
        text = r.look()
        for words in NOT_SAVED + (("prod ⏭️ not run",) if two else ()):
            assert words in text, (words, r.at, text[:300])
        assert not r.shows_run()
        r.click("record" if two else "The record of its run")
        assert r.shows_run() and "applied" in w.seen(r.html)  # the record itself says what it always did


@pytest.mark.parametrize("unreadable", [None, "unfinished_jobs", "jobs"])
@pytest.mark.parametrize("two", [False, True])
def test_the_same_reader_after_a_restart(watched, monkeypatch, two, unreadable):
    """ferry is killed before the page's end is saved; then the state file can't be read for a while."""
    w = watched(two=two, runs=deferring(two))
    readers = []

    def look():
        readers.append(Reader(w, pid))
        if two:
            readers[0].click("follow the run")
    with monkeypatch.context() as m:
        pid = not_saved(w, m)
        w.on_run(look)
        w.killed_at(m, w.svc, "_end_page")
    [r] = readers
    w.restart(recover=False)
    with monkeypatch.context() as m:
        if unreadable:
            m.setattr(w.svc.state, unreadable, disk_full)
        w.svc.recover_acks()
        w.svc.live.recover()
        if unreadable == "unfinished_jobs":
            assert "◌ Checking" in r.look() and not r.shows_run()
    if unreadable:
        w.turn()
    text = r.look()
    for words in NOT_SAVED:
        assert words in text, (words, r.at, text[:300])


@pytest.mark.parametrize("action", ["plan", "apply"])
@pytest.mark.parametrize("two", [False, True])
@pytest.mark.parametrize("recorded", [False, True])
def test_a_reader_of_a_job_that_was_cut_off(watched, monkeypatch, action, two, recorded):
    """In the run, or (`recorded`) after its record was stored and before the change was told."""
    w = watched(two=two)
    if action == "apply":
        w.planned()
    w.say(f"/ferry {action}")
    pid, readers = w.link(), []

    def look():
        if not readers:
            readers.append(Reader(w, pid))
            if two:
                readers[0].click("follow the run")
            if not recorded:
                raise Killed
    w.on_run(look)
    if recorded:
        def die(*a, **kw):
            readers[0].look()
            raise Killed
        monkeypatch.setattr(render, f"{action}_comment", die)
    with pytest.raises(Killed):
        w.one()
    monkeypatch.undo()
    [r] = readers
    assert "✅" not in r.look().split("Steps")[0].split("Inventories")[0], r.at
    w.restart()
    text = r.look()
    assert "⚠️ Interrupted" in text and "may have stopped part-way" in text, (r.at, text[:300])
    assert not r.shows_run()


def test_a_reader_of_a_run_after_which_the_rest_didnt_run(watched):
    w = watched(two=True, runs=[clean_run(), clean_run(), failed_run()])
    w.planned()
    w.say("/ferry apply")
    pid, readers = w.link(), []

    def look():
        readers.append(Reader(w, pid))
        readers[0].click("follow the run")
    w.on_run(look)
    w.one()
    text = readers[0].look()
    assert "❌ Failed" in text and "prod ⏭️ not run homelab didn't apply cleanly" in text


@pytest.mark.parametrize("saved", [True, False])
def test_what_an_open_page_is_told_between_the_run_and_the_end_of_its_job(watched, monkeypatch, saved):
    """The run's stream ends with the seal. The page asks for the job's then, and that one has the job's end."""
    w = watched(runs=[plan_with_deferred(), applied("ntp-1")])
    w.planned()
    w.say("/ferry apply")
    pid, readers, got = w.link(), [], []
    w.on_run(lambda: readers.append(Reader(w, pid)))
    real, threads = w.svc.state.applied_put, []

    def put(*a):
        [r] = readers
        assert r.stream()[-1][1] == "seal"
        assert "⏳ Finishing" in Reader(w, pid).look()  # who opens the link now
        threads.append(threading.Thread(target=lambda: got.append(r.stream(job=True))))
        threads[0].start()
        for _ in range(500):  # until it is connected
            if w.svc.live.job(pid).subscribers:
                break
            time.sleep(0.01)
        return real(*a) if saved else disk_full()
    monkeypatch.setattr(w.svc.state, "applied_put", put)
    w.one()
    for t in threads:
        t.join(10)
    [events] = got
    assert "Finishing" in events[0][2] and events[-1][1] == ("move" if saved else "end")
    text = readers[0].look()
    assert ("verified" in text) == saved and ("Not saved." in text) != saved
    assert w.svc.live.subscribers == 0


def test_a_run_by_its_own_address_is_as_before(watched, monkeypatch):
    """From an older comment or the list of a change's runs: no job on it, live or recorded."""
    w = watched(runs=[plan_with_deferred(), applied("ntp-1")])
    pid = not_saved(w, monkeypatch)
    seen = []

    def look():
        rid = Reader(w, pid).shows_run()
        status, _, r = w.get(f"/runs/{rid}")
        seen.append((rid, status, r.read().decode()))
    w.on_run(look)
    w.one()
    [(rid, status, live)] = seen
    assert status == 200 and f'data-run="{rid}"' in live and "data-live=1" in live
    assert "data-job" not in live and "/runs/job/" not in live
    status, _, r = w.get(f"/runs/{rid}")
    html = r.read().decode()
    assert status == 200 and "data-sealed=1" in html and "/runs/job/" not in html
    # Another run's id under the job's address is no way to that run: it shows the job.
    status, _, r = w.get(f"/runs/job/{pid}/01KCRB6T0M0000000000000000")
    assert status == 200 and "Not saved." in w.seen(r.read().decode())


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("cut", [False, True])
def test_a_run_that_is_over_always_says_so(watched, restarted, cut):
    """A page loaded, or a stream resumed, at the run's last word would else ask again for ever."""
    w = watched()
    w.say("/ferry plan")
    pid, seen = w.link(), []

    def look():
        seen.append(Reader(w, pid).shows_run())
        if cut:
            raise Killed
    w.on_run(look)
    if cut:
        with pytest.raises(Killed):
            w.one()
    else:
        w.one()
    if restarted or cut:
        w.restart()
    _, _, r = w.get(f"/runs/{seen[0]}/events?after=9999")
    assert [e for _, e, _ in parse_sse(r.read().decode())] == ["end" if cut else "seal"]


# ---- a job that stays open for now ------------------------------------------------------------------------

@pytest.mark.parametrize("broken,ran", [(("list_notes",), False), (("list_notes",), True),
                                        (("edit_note", "post_note"), False)])
def test_a_change_that_cant_be_read_or_told_yet(watched, monkeypatch, broken, ran):
    """The comment keeps what it said. The page says that this may be out of date, then moves on with it."""
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    if ran:
        w.killed_at(monkeypatch, w.svc, "_end_page")
    else:
        dies_in_run(w)
    before = w.bodies()
    with monkeypatch.context() as m:
        for name in broken:
            m.setattr(w.svc.vcs, name, lambda *a: 1 / 0)
        w.restart()
        assert w.bodies() == before and w.rows == ["running"] and not w.ended(pid)
        page = w.text(pid)
        assert "◌ Checking" in page and "may be out of date" in page and "Interrupted" not in page
        assert "▶" not in page and "Finishing" not in page
        _, _, r = w.get(f"/runs/job/{pid}/events?after=9")  # a browser that followed it before the restart
        got = []
        reader = threading.Thread(target=lambda: got.append(r.read().decode()))
        reader.start()
        w.svc.recover_acks(only=w.svc._unread)
        assert not w.ended(pid)
    w.svc.recover_acks(only=w.svc._unread)
    reader.join(10)
    events = parse_sse(got[0])
    assert "Checking" in events[0][2] and events[-1][1] == ("move" if ran else "end")
    assert w.ended(pid) and w.rows == ["ok" if ran else "error"]
    w.agree(pid, *([] if ran else ["⚠️ Interrupted", "may have stopped part-way"]))
    assert (w.page(pid)[0] == "run") == ran


def test_an_overview_whose_change_cant_be_read_yet(watched, monkeypatch):
    w = watched(two=True)
    w.say("/ferry plan")
    pid = w.link()
    dies_in_run(w, 2)
    with monkeypatch.context() as m:
        m.setattr(w.svc.vcs, "list_notes", lambda *a: 1 / 0)
        w.restart()
        assert "prod ◌ not known yet" in w.text(pid) and "record" in w.text(pid).split("homelab")[1]
    w.svc.recover_acks(only=w.svc._unread)
    w.agree(pid, "prod ⚠️ no record", "may have stopped part-way")


def test_a_state_file_that_cant_be_read_at_the_start(watched, monkeypatch):
    """Which pages belong to an open job isn't known then: none is closed, and this process's own go on."""
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    dies_in_run(w)
    w.restart(recover=False)
    with monkeypatch.context() as m:
        m.setattr(w.svc.state, "unfinished_jobs", disk_full)
        w.svc.recover_acks()
        w.svc.live.recover()
    assert "◌ Checking" in w.text(pid)
    w.say("/ferry plan --limit ntp-1")
    mine = w.link()
    w.svc.recover_acks(only=w.svc._unread)
    assert "◌ Waiting" in w.text(mine)
    assert "may have stopped part-way" in w.text(pid) and w.ended(pid)


def test_a_stop_that_couldnt_be_told(watched, monkeypatch):
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    with monkeypatch.context() as m:
        m.setattr(w.svc.vcs, "edit_note", lambda *a: 1 / 0)
        w.svc.stopping.set()
        w.svc.tell_waiting()
    assert "queued" in w.bodies()[-1] and not w.ended(pid)
    assert "⚠️ Stopped" in w.text(pid) and "couldn't be told yet" in w.text(pid)
    w.restart()
    page = w.agree(pid, "⚠️ Interrupted", "restarted before this job ran. Nothing ran")
    assert "couldn't be told" not in page


def test_a_row_that_is_closed_later_leaves_the_page_alone(watched, monkeypatch):
    """The change was told, and the row couldn't be closed: the next tries say nothing new, here neither."""
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    dies_in_run(w)
    w.restart(recover=False)
    with monkeypatch.context() as m:
        m.setattr(w.svc.state, "update_job", disk_full)
        w.svc.recover_acks()
        first, state = w.agree(pid, "⚠️ Interrupted"), w.svc.audit.store.live_job_get(pid)
        w.svc.recover_acks(only=w.svc._unread)
    w.svc.recover_acks(only=w.svc._unread)
    assert w.rows == ["error"] and w.text(pid) == first and w.svc.audit.store.live_job_get(pid) == state


def test_a_refusal_whose_row_wasnt_closed_keeps_its_end_and_takes_the_note(watched, monkeypatch):
    w = watched()
    w.say("/ferry apply")
    pid = w.link()
    w.killed_before_the_row_closes(monkeypatch)
    before = w.text(pid)
    w.restart()
    assert "⛔ Refused" in w.agree(pid, "restarted before it closed this job") and "Refused" in before


def test_an_own_job_whose_end_couldnt_be_saved_keeps_its_page(watched, monkeypatch):
    """Its row says "running" until the file can be written: it isn't a job of the last run (#194)."""
    w = watched()
    w.say("/ferry plan")
    pid, real = w.link(), w.svc.state.update_job
    with monkeypatch.context() as m:
        m.setattr(w.svc.state, "update_job",
                  lambda i, f: disk_full() if f.get("result") not in (None, "running") else real(i, f))
        assert w.one()["ok"]
    where = w.page(pid)
    w.svc.recover_acks()
    assert where[0] == "run" and w.page(pid) == where and w.rows == ["running"]
    w.svc._close_rows()
    assert w.rows == ["ok"] and w.page(pid) == where


# ---- a page whose own end is lost, and another job's page ------------------------------------------------

@pytest.mark.parametrize("two", [False, True])
def test_a_page_whose_end_couldnt_be_saved(watched, monkeypatch, two):
    """The audit file was full at the end, the state file wasn't: the next start asks the job's row."""
    w = watched(two=two)
    w.say("/ferry plan")
    pid, real = w.link(), w.svc.audit.store.live_job_save

    def save(page, state):
        if state["ended"] or any(i["state"] == "record" for i in state["invs"]):
            disk_full()
        real(page, state)
    monkeypatch.setattr(w.svc.audit.store, "live_job_save", save)
    assert w.one()["ok"]
    ended = w.page(pid)
    w.restart()
    if two:
        text = w.text(pid)
        assert "✅ Done" in text and PAGE_LOST in text and "prod ◌ not known" in text
        assert RUN_LINK.search(w.bodies()[0]).group(1) in w.page(pid)[1]
    else:
        assert w.page(pid) == ended and ended[0] == "run"


def test_pages_that_couldnt_be_closed_at_the_start_are_closed_later(watched, monkeypatch):
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    dies_in_run(w)
    w.restart(recover=False)
    now, stop = [NOW], w.svc.stopping
    w.svc.clock = lambda: now[0]
    for name in ("live_jobs_of", "live_jobs_unended"):
        monkeypatch.setattr(w.svc.audit.store, name, disk_full)
    w.svc.recover_acks()
    assert w.rows == ["error"] and not w.ended(pid)
    monkeypatch.undo()
    monkeypatch.setattr(w.svc.jobs, "get", lambda timeout: stop.set() or None)  # one turn of the worker
    now[0] += 61
    w.svc.worker(stop)
    assert w.ended(pid) and PAGE_LOST in w.text(pid)


@pytest.mark.parametrize("two", [False, True])
@pytest.mark.parametrize("read,after", [("jobs", 0), ("unfinished_jobs", 0), ("unfinished_jobs", 1)])
def test_a_state_file_that_cant_be_read_for_a_page_is_read_again(watched, monkeypatch, read, after, two):
    """No job is open, only a page. `after`: how many reads still go well (the first is the one for the comments)."""
    w = watched(two=two)
    w.say("/ferry plan")
    pid, save = w.link(), w.svc.audit.store.live_job_save
    monkeypatch.setattr(w.svc.audit.store, "live_job_save", lambda p, s: disk_full() if s["ended"] else save(p, s))
    assert w.one()["ok"] and w.rows == ["ok"]
    monkeypatch.undo()
    w.restart(recover=False)
    calls, real = [], getattr(w.svc.state, read)

    def broken(*a):
        calls.append(1)
        return real(*a) if len(calls) <= after else disk_full()
    with monkeypatch.context() as m:
        m.setattr(w.svc.state, read, broken)
        w.svc.recover_acks()
        assert "◌ Checking" in w.text(pid) and not w.ended(pid)
        w.turn()  # still broken: it stays, and is asked again
        assert "◌ Checking" in w.text(pid)
    w.turn()
    assert w.ended(pid) and not w.svc._pages_left
    assert "✅ Done" in w.text(pid) if two else w.page(pid)[0] == "run"


def test_a_page_that_isnt_taken_over_yet_isnt_asked_for_without_end(watched, monkeypatch):
    """The audit file couldn't be read at the start: its browsers wait (503) until the worker has it."""
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    dies_in_run(w)
    w.restart(recover=False)
    with monkeypatch.context() as m:
        m.setattr(w.svc.audit.store, "live_jobs_of", disk_full)
        m.setattr(w.svc.audit.store, "live_jobs_unended", disk_full)
        w.svc.recover_acks()
        status, head, _ = w.get(f"/runs/job/{pid}/events?after=1")
        assert status == 503 and head["Retry-After"]
    w.turn()
    assert w.ended(pid)
    _, _, r = w.get(f"/runs/job/{pid}/events?after=1")
    assert parse_sse(r.read().decode())[-1][1] == "end"


def test_a_page_that_isnt_saved_yet_is_kept_and_saved_later(watched, monkeypatch):
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    with monkeypatch.context() as m:
        m.setattr(w.svc.audit.store, "live_job_save", disk_full)
        w.one()
        w.svc.live._sweep(NOW + 10 ** 6)
    assert pid in w.svc.live.jobs and w.svc.audit.store.live_job_get(pid)["ended"] is None
    w.svc.live._sweep(NOW + 10 ** 6)
    assert pid not in w.svc.live.jobs and w.svc.audit.store.live_job_get(pid)["ended"]


def test_a_verdict_that_cant_be_read_doesnt_leave_the_page_running(watched, monkeypatch):
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    monkeypatch.setattr(w.svc.audit.store, "verdict", disk_full)
    assert w.one()["ok"]
    assert w.ended(pid) and w.page(pid)[0] == "run"


def test_a_page_of_a_newer_job_is_not_closed_by_an_older_row(watched, monkeypatch):
    """An older copy of the state file is back: its job 1 isn't the job 1 that has the newer page."""
    w = watched()
    now = [NOW]
    w.svc.clock = lambda: now[0]
    w.say("/ferry plan")
    old = w.link()
    dies_in_run(w)
    kept = w.db.read_bytes()
    w.db.unlink()
    w.restart(recover=False)  # the file was lost: the numbers start again
    now[0] += 60
    w.svc.state.saw_head(1, w.w.sha, NOW - 120)
    w.say("/ferry plan")
    new = w.link()
    dies_in_run(w)
    assert [w.svc.live.job(p).state["job"] for p in (old, new)] == [1, 1]
    w.db.write_bytes(kept)
    w.restart()
    assert w.rows == ["error"] and "may have stopped part-way" in w.agree(old)
    assert w.text(new).endswith("Starting homelab") and "ferry restarted before this job finished." in w.text(new)
    assert "comment" not in w.text(new).split("Steps")[0]


def test_two_pages_with_one_number_and_a_closed_row(watched):
    """The newer job ended well. The older page with its number doesn't take that end."""
    w = watched()
    w.say("/ferry plan")
    old = w.link()
    w.db.unlink()
    w.restart(recover=False)
    w.svc.state.saw_head(1, w.w.sha, NOW - 120)
    w.say("/ferry plan")
    new = w.link()
    assert w.one()["ok"]
    w.restart()
    assert "ferry restarted before this job finished." in w.text(old) and w.page(new)[0] == "run"


@pytest.mark.parametrize("two", [False, True])
def test_a_newer_job_of_the_change_keeps_its_page(watched, monkeypatch, two):
    """The old job is told of late: the job that waits or ran since then isn't touched."""
    w = watched(two=two)
    w.say("/ferry plan")
    old = w.link()
    dies_in_run(w)
    with monkeypatch.context() as m:
        m.setattr(w.svc.vcs, "list_notes", lambda *a: 1 / 0)
        w.restart()
    w.on_run(lambda: None)
    w.say("/ferry plan homelab")
    done = w.link()
    assert w.one()["ok"]
    w.say("/ferry apply homelab")
    waits = w.link()
    where = w.page(done)
    w.svc.recover_acks(only=w.svc._unread)
    assert "may have stopped part-way" in w.text(old) and w.page(done) == where and "◌ Waiting" in w.text(waits)


@pytest.mark.parametrize("shows", ["done", "skipped", "stopped", None])
def test_a_comment_that_has_its_end_gives_the_page_no_other(watched, monkeypatch, shows):
    """Killed between the comment's last edit and the page: nothing is added on the change, and the page points there."""
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    w.said[-1]["body"] = (w.svc._ack_body(w.svc.jobs.get_nowait(), shows, "why") if shows else
                          "### ferry plan: not run\n\nwhy")
    before = w.bodies()
    w.restart()
    word = {"done": "✅ Done", "skipped": "⏭️ Not run", "stopped": "⚠️ Stopped", None: "❌ Error"}[shows]
    assert w.bodies() == before and w.ended(pid) and word in w.text(pid) and PAGE_LOST in w.text(pid)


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


def test_past_the_caps_a_browser_is_told_to_come_back(watched):
    w = watched()
    w.say("/ferry plan")
    pid, seen = w.link(), []
    w.svc.live.total = 0

    def ask(path):
        status, head, r = w.get(path + "/events")
        seen.append((status, head["Retry-After"], r.read().decode()))
    ask(f"/runs/job/{pid}")
    w.on_run(lambda: ask(f"/runs/{Reader(w, pid).shows_run()}"))
    w.one()
    assert seen == [(503, "30", "too many live viewers on this ferry\n")] * 2 and w.svc.live.subscribers == 0


def test_audit_off_changes_nothing(watched):
    w = watched(pages=False)
    w.say("/ferry plan homelab")
    assert w.said[0]["body"].endswith("queued (job 1)")
    bodies = []
    w.on_run(lambda: bodies.append(w.said[0]["body"]))
    w.one()
    assert bodies[0].endswith("running (job 1)")
    assert w.posted and all("target_url" not in s for s in w.posted)


def test_a_page_that_cant_be_stored_is_never_linked(watched, monkeypatch):
    w = watched()
    monkeypatch.setattr(w.svc.audit.store, "live_job_begin", lambda *a: 1 / 0)
    w.say("/ferry plan")
    assert "http" not in w.said[0]["body"]
    during = []
    w.on_run(lambda: during.append(w.said[0]["body"]))
    assert w.one()["ok"]
    assert "Live: `homelab` " in during[0] and RUN_LINK.search(during[0])  # the run's own link, as before
    assert all("target_url" not in s for s in w.posted)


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
