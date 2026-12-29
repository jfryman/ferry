"""Webhooks answered at once (#93, #137), attacked over real HTTP and with kills at every step: the code host never
waits for its own API, what was answered happens once, and a job never exists without a passed access check.
The state is the real SQLite file. Every case runs against both backends."""

import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from test_gitlab_service import MR as GL_MR
from test_gitlab_service import SECRET as GL_SECRET
from test_restart import Killed, Restartable
from test_service import NOW, NOW_ISO, R, sign

from ferry.service import BoundedHTTPServer, make_handler
from ferry.state import MemoryState, SQLiteState

API_SECONDS = 8  # what one call to the code host takes in the slow tests
COMMANDS = ["/ferry plan", "/ferry apply", "/ferry unlock", "/ferry help", "/ferry nonsense",
            "/ferry release homelab 00000000 checked"]


class Change(Restartable):
    def __init__(self, kind, repo, tmp_path, **kw):
        super().__init__(kind, repo, tmp_path, **kw)
        self.n = 0
        self.svc.inbox.RETRY_SECONDS = 0.05
        self.at(NOW_ISO)

    def at(self, stamp):
        """When the code host says that ferry's comments are written."""
        w, post = self.w, type(self.w)._post
        route = ("POST", f"{GL_MR}/notes" if self.gitlab else f"{R}/issues/1/comments")

        def stamped(q, d):
            status, note = post(w, q, d)
            note["created_at"] = stamp
            return status, note
        (w.gl if self.gitlab else w.gh).routes[route] = stamped

    @property
    def client(self):
        return self.svc.vcs.client

    def event(self, what, user=None, **kw):
        """(event name, exact body): "opened", "push", "closed", or a comment."""
        w = self.w
        if what in ("opened", "push", "closed"):
            if self.gitlab:
                name, ev = "Merge Request Hook", w.mr_event(
                    {"opened": "open", "push": "update", "closed": "close"}[what],
                    oldrev="c" * 40 if what == "push" else None, **({"user": user} if user else {}), **kw)
            else:
                name, ev = "pull_request", w.pr_event({"push": "synchronize"}.get(what, what), sender=user, **kw)
        else:
            name, ev = ("Note Hook", w.note_event(what, user=user or "alice", **kw)) if self.gitlab else \
                       ("issue_comment", w.comment_event(what, user=user or "james", **kw))
        self.n += 1
        return name, json.dumps({**ev, "_n": self.n}).encode()

    def headers(self, event, key=None):
        name, body = event
        key = key or f"k{json.loads(body)['_n']}"
        if self.gitlab:
            return {"X-Gitlab-Event": name, "X-Gitlab-Token": GL_SECRET.decode(), "Idempotency-Key": key}
        return {"X-GitHub-Event": name, "X-GitHub-Delivery": key, "X-Hub-Signature-256": sign(body)}

    def post(self, httpd, event, key=None):
        """(status, text) as the code host sees it."""
        req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}/webhook", data=event[1],
                                     headers=self.headers(event, key))
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, r.read().decode().strip()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode().strip()

    def accept(self, event):
        """The answer, and a kill right after it: the intake thread never gets to run."""
        with pytest.MonkeyPatch.context() as m:
            m.setattr(self.svc.inbox, "start", lambda: None)
            assert self.svc.receive(self.headers(event), event[1], background=True) == (202, "received")

    def restart(self, recover=True, serve=False):
        super().restart(recover=False)
        self.svc.inbox.RETRY_SECONDS = 0.05
        if recover:
            self.svc.recover_unlocks()  # as serve() does
            self.svc.recover_acks()
            self.svc.inbox.recover()
            self.settle()

    def settle(self):
        """The intake thread has nothing left to do."""
        assert until(lambda: not self.svc.inbox._items), self.svc.inbox._items

    def slow(self, seconds=API_SECONDS):
        """Every call to the code host takes that long, until the returned event is set."""
        go, calls, real = threading.Event(), [], self.client._transport

        def transport(method, url, headers, body):
            calls.append((method, url))
            go.wait(seconds)
            return real(method, url, headers, body)
        self.client._transport = transport
        return go, calls

    def down(self):
        """The code host can't be reached, until the returned function is called."""
        real = self.client._transport

        def transport(*a):
            raise ConnectionError("no route to host")
        self.client._transport = transport
        return lambda: setattr(self.client, "_transport", real)

    def queued(self):
        return [(j.action, j.sha, j.user) for j in self.svc.jobs.queue]


@contextmanager
def serving(svc, slots=32):
    httpd = BoundedHTTPServer(("127.0.0.1", 0), make_handler(svc), slots)
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


def until(cond, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture(params=["github", "gitlab"])
def kind(request):
    return request.param


@pytest.fixture
def side(kind, repo, tmp_path):
    s = Change(kind, repo, tmp_path)
    yield s
    s.svc.stopping.set()
    s.svc.inbox.join()


# ---- the answer -----------------------------------------------------------------------------------

@pytest.mark.parametrize("what,user", [
    ("opened", None), ("push", None), ("push", "mallory"), ("closed", None), *[(c, None) for c in COMMANDS],
    ("/ferry apply", "mallory"), ("looks good", None)])
def test_the_answer_never_waits_for_the_code_host(side, what, user):
    go, calls = side.slow()
    event = side.event(what, user)
    with serving(side.svc) as httpd:
        try:
            start = time.monotonic()
            status, text = side.post(httpd, event)
            took = time.monotonic() - start
        finally:
            go.set()
        assert status == 202 and took < 1, (took, text)
        side.settle()
    if what == "looks good":
        assert not calls


def test_a_burst_is_answered_at_once_and_queued_in_order(side):
    """Every event waits for calls of its own, and none for those of another."""
    go, _ = side.slow()
    events = [side.event(f"/ferry plan --tags t{i}") for i in range(12)]
    with serving(side.svc, slots=2) as httpd:
        try:
            for event in events:
                start = time.monotonic()
                assert side.post(httpd, event) == (202, "received")
                assert time.monotonic() - start < 1
            assert side.svc.queued() == 12  # what /healthz and the metric show
        finally:
            go.set()
        assert until(lambda: side.svc.jobs.qsize() == 12)
        side.settle()
    assert [j.tags for j in side.svc.jobs.queue] == [f"t{i}" for i in range(12)]
    assert [c["body"].count("queued") for c in side.said] == [1] * 12
    assert [j.ack for j in side.svc.jobs.queue] == [c["id"] for c in side.said]  # oldest job, oldest comment
    assert side.svc.state.intake_rows() == []


def test_a_slow_check_still_decides(side):
    """GitLab's four seconds are gone: "yes" is as good when it comes late, and "no" too."""
    go, calls = side.slow()
    with serving(side.svc) as httpd:
        side.post(httpd, side.event("/ferry plan"))
        side.post(httpd, side.event("/ferry apply", "mallory"))
        assert until(lambda: calls) and side.svc.jobs.empty() and not side.said
        go.set()
        side.settle()
    assert [q[0] for q in side.queued()] == ["plan"]
    assert "@mallory doesn't have it" in side.said[-1]["body"]
    assert 'reason="no_access"} 1' in side.svc.render_metrics()


def test_the_comments_stay_queued_running_result(side, monkeypatch):
    """With a worker that is ready to start before the ack is out."""
    seen, post, edit = [], side.svc.vcs.post_note, side.svc.vcs.edit_note

    def state(body):
        return next((s for s in ("queued", "running") if s in body.splitlines()[0]), "result")

    monkeypatch.setattr(side.svc.vcs, "post_note", lambda n, b: (time.sleep(0.1), seen.append(state(b)), post(n, b))[2])
    monkeypatch.setattr(side.svc.vcs, "edit_note", lambda n, i, b: (seen.append(state(b)), edit(n, i, b))[1])
    stop = threading.Event()
    worker = threading.Thread(target=side.svc.worker, args=(stop,), daemon=True)
    worker.start()
    with serving(side.svc) as httpd:
        side.post(httpd, side.event("/ferry plan"))
        assert until(lambda: side.rows == ["ok"], 15)
    stop.set()
    worker.join()
    assert seen == ["queued", "running", "result"] and len(side.said) == 1


def test_a_queued_status_never_comes_after_running(side):
    """The status says "queued" before the worker can have the job, and only where there is something to wait for."""
    name = "ferry/plan: homelab"
    side.svc._inventories = ("homelab",)
    side.say("/ferry plan")
    assert side.statuses(name) == []
    side.say("/ferry plan --tags x")
    assert [d for _, d in side.statuses(name)] == ["queued"]
    real, seen = side.svc._post_status, []
    side.svc._post_status = lambda *a: (seen.append((a[4], side.svc.jobs.qsize())), real(*a))
    side.say("/ferry plan --tags y")
    assert seen == [("queued", 2)]  # its own job isn't in yet


def test_the_same_delivery_twice_is_one_job(side):
    go, calls = side.slow()
    event = side.event("/ferry plan")
    again = event[0], json.dumps({**json.loads(event[1]), "x": 1}).encode()
    with serving(side.svc) as httpd:
        assert side.post(httpd, event, "k1") == (202, "received")
        assert until(lambda: calls)
        assert side.post(httpd, event, "k1") == (200, "duplicate delivery")  # while the first is at it
        assert side.post(httpd, again, "k2") == (200, "duplicate comment")
        go.set()
        side.settle()
        assert side.post(httpd, event, "k1") == (200, "duplicate delivery")
    assert side.svc.jobs.qsize() == 1


# ---- who may --------------------------------------------------------------------------------------

@pytest.mark.parametrize("command", ["/ferry plan", "/ferry apply", "/ferry unlock", "/ferry release homelab 00000000 x"])
@pytest.mark.parametrize("killed", [False, True])
def test_someone_without_the_right_runs_nothing(side, command, killed):
    event = side.event(command, "mallory")
    if killed:
        side.accept(event)
        side.restart()
    else:
        with serving(side.svc) as httpd:
            assert side.post(httpd, event) == (202, "received")
            side.settle()
    assert side.svc.jobs.empty() and side.rows == [] and not side.runner.requests
    [said] = side.said
    assert "@mallory doesn't have it" in said["body"]


@pytest.mark.parametrize("error", [ValueError("not json"), KeyError("id"), ConnectionError("reset")])
@pytest.mark.parametrize("what", ["/ferry apply", "opened"])
def test_a_check_that_fails_never_queues(side, monkeypatch, error, what):
    def broken(user):
        raise error

    event = side.event(what)
    with serving(side.svc) as httpd:
        with monkeypatch.context() as m:
            m.setattr(side.svc.vcs, "can_apply", broken)
            side.post(httpd, event)
            side.settle()
        [said] = side.said
        assert side.svc.jobs.empty()
        if what == "opened":  # nobody commented: which plan is missing, and how to get it
            assert "automatic plan" in said["body"] and "`/ferry plan`" in said["body"] and side.w.sha[:12] in said["body"]
        else:
            assert "Nothing queued" in said["body"]
        assert 'reason="access_unavailable"} 1' in side.svc.render_metrics()
        assert side.post(httpd, event) == (202, "received")  # it may come again (#195)
        side.settle()
    assert side.svc.jobs.qsize() == 1


# ---- the code host is away ------------------------------------------------------------------------

@pytest.mark.parametrize("what", ["/ferry plan", "opened", "/ferry help"])
def test_an_outage_delays_an_answered_event(side, what):
    """Neither asked nor told: it is tried again, and nothing is said about it."""
    up = side.down()
    with serving(side.svc) as httpd:
        assert side.post(httpd, side.event(what)) == (202, "received")
        time.sleep(0.3)
        assert side.svc.jobs.empty() and len(side.svc.state.intake_rows()) == 1
        up()
        side.settle()
    assert len(side.said) == 1 and side.svc.jobs.qsize() == (what != "/ferry help")
    assert side.svc.state.intake_rows() == []


def test_an_outage_that_lasts_ends_the_wait_and_is_counted(side):
    now = [NOW]
    side.svc.clock = lambda: now[0]
    event = side.event("/ferry plan")
    up = side.down()
    with serving(side.svc) as httpd:
        side.post(httpd, event)
        time.sleep(0.2)
        now[0] += 601  # max_event_age_minutes
        time.sleep(0.15)
        assert len(side.svc.state.intake_rows()) == 1
        assert not side.said and side.svc.jobs.empty()
        up()
        side.settle()
        [notice] = side.said
        assert "didn't run" in notice["body"] and "Comment it again" in notice["body"]
        assert side.svc.jobs.empty()
        now[0] = NOW  # new fixture comments are stamped NOW
        assert side.post(httpd, fresh_comment(side, "/ferry plan")) == (202, "received")
        side.settle()
    assert side.svc.jobs.qsize() == 1


def fresh_comment(side, command):
    event, raw = side.event(command)
    body = json.loads(raw)
    body["object_attributes" if side.gitlab else "comment"]["id"] = 999
    return event, json.dumps(body).encode()


@pytest.mark.parametrize("fault,delay", [
    ("primary", 11), ("secondary", 7), ("forbidden", None), ("429", 60),
    ("502", None), ("offline", None),
])
@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("event", ["/ferry plan", "opened", "closed"])
def test_outage_table(side, monkeypatch, fault, delay, old, restart, event):
    """The expectation is independent of the client's error classification."""
    now = [NOW]
    side.svc.clock = lambda: now[0]
    original = side.client._transport
    wait_started, resume = threading.Event(), threading.Event()
    calls, waits = [], []
    limit = 0 if fault in ("502", "offline") or (side.gitlab and fault != "429") else delay
    denied = fault == "forbidden" or (side.gitlab and fault in ("primary", "secondary"))
    available = False

    def transport(*args):
        calls.append(now[0])
        if available:
            return original(*args)
        if fault == "offline":
            raise ConnectionError("forge unavailable")
        if fault == "primary":
            return 403, b'{"message":"API rate limit exceeded"}', {
                "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(NOW + 11)}
        if fault == "secondary":
            return 403, b'{"message":"You have exceeded a secondary rate limit"}', {"Retry-After": "7"}
        if fault == "forbidden":
            return 403, b'{"message":"Resource not accessible by integration"}'
        return int(fault), b'{}'

    def control_wait(svc):
        wait = svc.inbox._wake.wait

        def paused(seconds=None):
            if seconds == 0.5:  # idle inbox
                return wait(seconds)
            waits.append(seconds)
            wait_started.set()
            while not resume.is_set():
                wait(0.01)
                if svc.stopping.is_set():
                    return True
            return svc.stopping.is_set()

        monkeypatch.setattr(svc.inbox._wake, "wait", paused)

    side.client._transport = transport
    control_wait(side.svc)
    delivery = side.event(event)
    if event == "closed":
        side.accept(delivery)
        now[0] += 601 if old else 1
        if restart:
            side.restart()
            assert [j.action for j in side.svc._left] == ["unlock"]
        else:
            side.svc.inbox.start()
            side.settle()
            assert [j.action for j in side.svc.jobs.queue] == ["unlock"]
        assert calls == [] and not side.said
        return
    with serving(side.svc) as httpd:
        assert side.post(httpd, delivery) == (202, "received")
        if denied:
            side.settle()
            assert not waits and side.svc.jobs.empty() and not side.said
            return
        assert wait_started.wait(2)
        if limit:
            assert waits == [limit] and calls == [NOW]
        if restart:
            stopped_at = time.monotonic()
            side.svc.stopping.set()
            side.svc.inbox.join()
            assert time.monotonic() - stopped_at < 1
            side.restart(recover=False)
            control_wait(side.svc)
            wait_started.clear()
            if limit:
                side.svc.inbox.recover()
                assert wait_started.wait(2)
                assert waits == [limit, limit] and calls == [NOW]
        now[0] += 601 if old else (limit or 1)
        available = True
        resume.set()
        if restart and not limit:
            side.svc.inbox.recover()
        side.settle()
    assert side.svc.state.intake_rows() == []
    assert side.svc.jobs.qsize() == (not old)
    [note] = side.said
    assert ("didn't run" in note["body"]) == old


# ---- a full queue ---------------------------------------------------------------------------------

def test_a_full_queue_counts_what_is_only_answered(side):
    side.svc.jobs.maxsize = 2
    go, _ = side.slow()
    events = [side.event(f"/ferry plan --tags t{i}") for i in range(3)]
    with serving(side.svc) as httpd:
        assert [side.post(httpd, e)[0] for e in events] == [202, 202, 503]
        go.set()
        side.settle()
        assert side.svc.jobs.qsize() == 2
        side.svc.jobs.get_nowait()
        assert side.post(httpd, events[2]) == (202, "received")  # refused then, so not a duplicate now
        side.settle()
    assert 'reason="queue_full"} 1' in side.svc.render_metrics()


def test_what_was_answered_waits_for_its_place(side):
    """The queue filled up with something else after the answer."""
    side.svc.jobs.maxsize = 1
    go, calls = side.slow()
    with serving(side.svc) as httpd:
        side.post(httpd, side.event("/ferry plan"))
        assert until(lambda: calls)
        side.svc.jobs.put_nowait("drift")
        go.set()
        time.sleep(0.5)
        assert len(side.svc.state.intake_rows()) == 1
        assert side.svc.jobs.get_nowait() == "drift"
        assert until(lambda: side.svc.jobs.qsize() == 1)
        side.settle()
    assert len(side.said) == 1  # its ack, once


# ---- how often the code host is asked --------------------------------------------------------------

@pytest.mark.parametrize("two", [False, True])
def test_a_plan_that_reaches_no_host_asks_once(repo, tmp_path, two, kind):
    """The calls from the webhook to the last status, for one and for two inventories. Before: 15 and 25 on
    GitHub, 18 and 28 on GitLab."""
    s = Change(kind, repo, tmp_path, two=two)
    s.svc._inventories = ("homelab", "prod") if two else ("homelab",)
    if s.gitlab:
        s.w.gl.routes[("GET", f"{GL_MR}/diffs")] = [{"old_path": "README.md", "new_path": "README.md"}]
    else:
        s.w.gh.routes[("GET", f"{R}/pulls/1/files")] = [{"filename": "README.md"}]
    _, calls = s.slow(0)
    event = s.event("opened")
    s.svc.handle_request(s.headers(event), event[1])
    assert s.one()["ok"] and not s.runner.requests
    assert len(calls) == {"github": (9, 13), "gitlab": (12, 16)}[kind][two], calls
    assert len(s.said) == 1 + two and all("ferry:plan" in b for b in s.bodies())
    for inv in s.svc._inventories:
        assert s.statuses(f"ferry/plan: {inv}")[-1] == ("success", "no host is affected")
        assert s.statuses(f"ferry/apply: {inv}")[-1] == ("success", "nothing to apply")


def test_a_plan_that_reaches_hosts_reads_the_change_again(side, monkeypatch):
    """Closed between the job's start and the plan: no run, and no lock that nobody would free."""
    side.say("/ferry plan")
    real = side.svc.vcs.changed_files

    def files(number):
        side.w.closed = True
        return real(number)
    monkeypatch.setattr(side.svc.vcs, "changed_files", files)
    result = side.one()
    assert not result["ok"] and not side.runner.requests and "MR is closed" in side.said[-1]["body"]


# ---- a kill between the answer and the job's first row --------------------------------------------

def die(*a, **kw):
    raise Killed


def killed(side, event, where, name, after=False):
    """Deal with the event; ferry dies when it calls (or, `after`, has called) where.name."""
    real = getattr(where, name)

    def then(*a, **kw):
        real(*a, **kw)
        raise Killed
    with pytest.MonkeyPatch.context() as m:
        m.setattr(where, name, then if after else die)
        with pytest.raises(Killed):
            side.svc.handle_request(side.headers(event), event[1])


STEPS = [("svc", "_act", False), ("vcs", "bot_username", False), ("vcs", "can_apply", False), ("vcs", "can_apply", True),
         ("vcs", "get_change_request", False), ("vcs", "get_change_request", True), ("svc", "_pin_head", True),
         ("svc", "_enqueue", False), ("state", "open_job", False)]


def of(side, where):
    return {"svc": side.svc, "vcs": side.svc.vcs, "state": side.svc.state}[where]


@pytest.mark.parametrize("command", ["/ferry plan", "/ferry unlock"])
@pytest.mark.parametrize("where,name,after", [("inbox", "", False), *STEPS])
def test_a_kill_before_the_first_row_loses_and_doubles_nothing(side, command, where, name, after):
    if command == "/ferry unlock" and name == "_pin_head":
        pytest.skip("an unlock isn't pinned to a head")
    event = side.event(command)
    if where == "inbox":
        side.accept(event)
    else:
        killed(side, event, of(side, where), name, after)
    assert not side.said
    side.restart()
    assert [q[0] for q in side.queued()] == [command.split()[1]] and side.rows == ["queued"]
    assert len(side.said) == 1 and "queued" in side.said[0]["body"]
    assert side.svc.state.intake_rows() == []
    assert side.svc.handle_request(side.headers(event), event[1]) == (200, "duplicate delivery")
    side.restart()  # and once more: from here on it is the job's row that a restart finds (#194)
    assert side.svc.jobs.empty() and len(side.said) == 1 and "Nothing ran" in side.said[0]["body"]


@pytest.mark.parametrize("what", ["opened", "push"])
@pytest.mark.parametrize("where,name,after", [("inbox", "", False), ("vcs", "can_apply", False), ("state", "open_job", False)])
def test_a_kill_before_an_automatic_plan_is_queued(side, what, where, name, after):
    event = side.event(what)
    if where == "inbox":
        side.accept(event)
    else:
        killed(side, event, of(side, where), name, after)
    side.restart()
    assert [q[:2] for q in side.queued()] == [("plan", side.w.sha)] and len(side.said) == 1


def test_a_kill_right_after_the_first_row_is_the_rows_business(side):
    """The row and the saved event change places in one step: never both, never neither."""
    event = side.event("/ferry plan")
    killed(side, event, side.svc.state, "open_job", after=True)
    assert side.svc.state.intake_rows() == [] and side.rows == ["queued"]
    side.restart()
    assert side.svc.jobs.empty() and side.rows == ["error"]
    assert len(side.said) == 1 and "Nothing ran" in side.said[0]["body"]


def test_an_automatic_plan_without_an_ack_keeps_its_event_until_it_starts(side):
    """Into a branch that ferry doesn't know yet: such a job has no row while it waits."""
    side.svc._bases = frozenset({"other"})
    side.svc.settings.default_branch = "main"
    event = side.event("opened")
    assert side.svc.handle_request(side.headers(event), event[1]) == (202, "plan queued")
    assert side.rows == [] and len(side.svc.state.intake_rows()) == 1
    side.restart()
    assert len(side.queued()) == 1 and len(side.svc.state.intake_rows()) == 0
    assert side.one()["ok"] and side.rows == ["ok"]


def test_a_job_that_ends_without_a_row_leaves_no_event(side):
    side.svc._bases = frozenset({"other"})
    event = side.event("opened")
    side.svc.handle_request(side.headers(event), event[1])
    side.w.closed = True
    assert side.one()["skipped"]
    assert side.svc.state.intake_rows() == []


@pytest.mark.parametrize("action", ["accepted", "killed at the queue"])
def test_a_close_is_kept_over_a_kill(side, action):
    side.say("/ferry plan")
    assert side.one()["ok"] and side.w.locks.get("homelab").holder == 1
    side.w.closed = True
    event = side.event("closed")
    if action == "accepted":
        side.accept(event)
    else:
        killed(side, event, side.svc.state, "open_job")
    side.restart()
    side.svc._left_at = 0
    side.svc.recover_drift = lambda: setattr(side.svc, "_drift_recovery_pending", False)  # no old run is left
    side.svc._run_left()
    assert side.w.locks.get("homelab") is None and side.svc.state.intake_rows() == []
    side.restart()
    assert side.svc._left == []


def test_events_after_a_restart_come_in_their_order(side):
    for i in range(4):
        side.accept(side.event(f"/ferry plan --tags t{i}"))
    side.restart()
    assert [j.tags for j in side.svc.jobs.queue] == ["t0", "t1", "t2", "t3"]


# ---- a reply is given once ------------------------------------------------------------------------

@pytest.mark.parametrize("command,user", [("/ferry apply", "mallory"), ("/ferry help", None), ("/ferry plan --limit '@x'", None)])
@pytest.mark.parametrize("arrived", [True, False])
def test_a_kill_around_a_reply_repeats_no_reply_and_no_decision(side, command, user, arrived):
    event = side.event(command, user)
    killed(side, event, side.svc.vcs, "post_note", after=arrived)
    assert len(side.said) == int(arrived)
    side.w.writers = side.w.developers = {"james", "pip", "alice", "bob", "mallory"}  # they may, by now
    side.restart()
    assert len(side.said) == 1 and side.svc.jobs.empty() and side.svc.state.intake_rows() == []


def test_an_older_reply_of_the_same_words_is_not_this_one(side):
    side.at(datetime.fromtimestamp(NOW - 3600, timezone.utc).isoformat())
    side.say("/ferry apply", "mallory")
    side.at(NOW_ISO)
    killed(side, side.event("/ferry apply", "mallory"), side.svc.vcs, "post_note")
    side.restart()
    assert len(side.said) == 2 and side.said[0]["body"] == side.said[1]["body"]


@pytest.mark.parametrize("what", ["/ferry apply", "opened"])
def test_saved_event_is_too_old(side, what):
    side.accept(side.event(what))
    side.svc.clock = lambda: NOW + 3600
    side.restart()
    [said] = side.said
    assert side.svc.jobs.empty() and "didn't run: the event was" in said["body"]
    assert ("`/ferry plan`" in said["body"]) == (what == "opened")
    side.restart()
    assert len(side.said) == 1


def test_a_release_cut_off_before_its_reply_says_that_it_happened(side):
    side.svc.vcs.is_human = lambda user: True
    side.svc.state.block_put({"run_id": "r1", "inventory": "homelab", "code": "0a1b2c3d", "deadline": NOW - 5, "at": NOW - 60})
    event = side.event("/ferry release homelab 0a1b2c3d hosts are fine")
    killed(side, event, side.svc.inventory_blocks, "release", after=True)
    assert side.svc.state.blocks() == [] and not side.said
    side.restart()
    [said] = side.said
    assert "block released" in said["body"] and len(side.svc.state.block_audit()) == 1


# ---- a stop ---------------------------------------------------------------------------------------

def test_a_stop_leaves_the_rest_to_the_next_ferry(side):
    go, calls = side.slow()
    with serving(side.svc) as httpd:
        side.post(httpd, side.event("/ferry plan"))
        side.post(httpd, side.event("/ferry apply", "mallory"))
        assert until(lambda: calls)
        side.svc.stopping.set()  # SIGTERM
        assert side.post(httpd, side.event("/ferry plan"))[0] == 503
        go.set()
        side.svc.inbox.join()
    assert side.svc.jobs.empty() and not side.said and len(side.svc.state.intake_rows()) == 2
    side.svc.stopping.clear()
    side.restart()
    assert [q[0] for q in side.queued()] == ["plan"] and len(side.said) == 2


def test_standby_refuses_before_it_saves(side):
    side.svc.standby = True
    with serving(side.svc) as httpd:
        assert side.post(httpd, side.event("/ferry plan"))[0] == 503
    assert side.svc.state.intake_rows() == [] and not side.said
    assert 'reason="standby"} 1' in side.svc.render_metrics()


# ---- the state file -------------------------------------------------------------------------------

@pytest.mark.parametrize("make", [lambda p: MemoryState(), lambda p: SQLiteState(p / "s.db")])
def test_the_saved_events(tmp_path, make):
    st = make(tmp_path)
    [a, b] = st.intake_put(["d1", ""], "c1", 1.0, [{"n": 1}, {"n": 2}])
    assert st.intake_put(["d1"], "c2", 1.0, [{}]) == "delivery"
    assert st.intake_put(["d2"], "c1", 1.0, [{}]) == "comment"
    assert st.intake_put(["d2"], "", 1.0, [{}]) == "delivery"
    assert st.intake_rows() == [(a, {"n": 1}), (b, {"n": 2})]
    st.intake_set(b, {"n": 3})
    st.open_job({"action": "plan"}, a)
    assert st.intake_rows() == [(b, {"n": 3})]
    st.intake_drop(b, ["d1", "c1"])
    assert st.intake_rows() == [] and isinstance(st.intake_put(["d1"], "c1", 1.0, [{}]), list)


def test_the_state_file_holds_no_payload(side):
    """What people write beside a command, and what the code host tells about them, isn't kept."""
    side.accept(side.event("/ferry plan\n\nthe password is hunter2"))
    side.accept(side.event("opened"))
    text = json.dumps(side.svc.state.intake_rows())
    assert "hunter2" not in text and "repository" not in text and "object_attributes" not in text


def test_live_http_rate_limit_outlasts_event_age(side):
    if side.gitlab:
        pytest.skip("exercises GitHub's HTTP 403 rate-limit headers")
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    began = time.monotonic()
    side.svc.clock = lambda: NOW + time.monotonic() - began
    side.svc.settings.max_event_age_minutes = 0.0125
    received = []
    lifted = threading.Event()
    client = side.client
    normal_api, normal_transport = client.api_url, client._transport

    class Forge(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(time.monotonic())
            if lifted.is_set():
                status, body = normal_transport(self.command, normal_api + self.path, self.headers, None)
                self.send_response(status)
            else:
                body = b'{"message":"API rate limit exceeded"}'
                self.send_response(403)
                self.send_header("X-RateLimit-Remaining", "0")
                self.send_header("Retry-After", "1")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            status, body = normal_transport(self.command, normal_api + self.path, self.headers, data)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

    from ferry.vcs.github import urllib_transport
    forge = ThreadingHTTPServer(("127.0.0.1", 0), Forge)
    thread = threading.Thread(target=forge.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    client.api_url = f"http://127.0.0.1:{forge.server_port}"
    client._transport = urllib_transport
    try:
        with serving(side.svc) as httpd:
            assert side.post(httpd, side.event("/ferry plan")) == (202, "received")
            assert until(lambda: len(received) == 1)
            time.sleep(0.8)
            assert len(received) == 1 and side.svc.jobs.empty() and not side.said
            assert side.svc.state.intake_rows()
            lifted.set()
            side.settle()
            assert received[1] - received[0] >= 1
            [note] = side.said
            assert "didn't run" in note["body"] and "Comment it again" in note["body"]
            assert side.svc.jobs.empty()
            print("HTTP webhook 202; rate limit outlasted age; exactly one expiry notice and no job")
            side.svc.clock = lambda: NOW
            assert side.post(httpd, fresh_comment(side, "/ferry plan")) == (202, "received")
            side.settle()
            assert [j.action for j in side.svc.jobs.queue] == ["plan"]
            print("Fresh comment: HTTP 202; exactly one plan")
    finally:
        forge.shutdown()
        forge.server_close()
        thread.join()


def test_expiry_reply_survives_lost_response(side):
    now = [NOW]
    side.svc.clock = lambda: now[0]
    side.accept(side.event("/ferry plan"))
    now[0] += 601
    real = side.client._transport

    def after_post(*args):
        reply = real(*args)
        if args[0] == "POST":
            side.client._transport = real
            raise ConnectionError("response lost after posting")
        return reply

    side.client._transport = after_post
    side.svc.inbox.start()
    side.settle()
    assert side.svc.jobs.empty() and side.svc.state.intake_rows() == []
    [notice] = side.said
    assert "didn't run" in notice["body"]


def test_age_checked_again_after_slow_access_lookup(side, monkeypatch):
    now = [NOW]
    side.svc.clock = lambda: now[0]
    real = side.svc.vcs.can_apply

    def slow(user):
        allowed = real(user)
        now[0] += 601
        return allowed

    monkeypatch.setattr(side.svc.vcs, "can_apply", slow)
    side.accept(side.event("/ferry plan"))
    side.accept(side.event("closed"))
    side.svc.inbox.start()
    side.settle()
    [notice] = side.said
    assert "didn't run" in notice["body"]
    assert [j.action for j in side.svc.jobs.queue] == ["unlock"]


def test_rate_limited_refusal_is_replayed_without_rechecking_rights(side, monkeypatch):
    posted = threading.Event()
    now = [NOW]
    side.svc.clock = lambda: now[0]
    real = side.client._transport
    waits = []

    def transport(method, url, headers, data):
        if method == "POST" and not waits:
            posted.set()
            return 429, b'{}'
        return real(method, url, headers, data)

    real_wait = side.svc.inbox._wake.wait

    def wait(delay):
        if delay == 0.5:  # idle inbox
            return real_wait(delay)
        waits.append(delay)
        now[0] += delay
        # The original denial stays decided even if access changes meanwhile.
        monkeypatch.setattr(side.svc.vcs, "can_apply", lambda user: True)
        return False

    monkeypatch.setattr(side.svc.inbox._wake, "wait", wait)
    monkeypatch.setattr(side.svc.vcs, "can_apply", lambda user: False)
    side.client._transport = transport
    side.accept(side.event("/ferry plan"))
    side.svc.inbox.start()
    side.settle()
    [notice] = side.said
    assert posted.is_set() and waits == [60]
    assert "doesn't have it" in notice["body"]
    assert side.svc.jobs.empty() and not side.svc.state.intake_rows()


def test_gitlab_diff_versions_outage_defers_the_command(side, monkeypatch):
    if not side.gitlab:
        pytest.skip("GitLab fetches the diff version")
    now = [NOW]
    side.svc.clock = lambda: now[0]
    real = side.client._transport
    calls, waits = [], []

    def transport(method, url, headers, data):
        calls.append((now[0], url))
        if "/versions" in url and len(waits) < 2:
            return 429, b'{}'
        return real(method, url, headers, data)

    real_wait = side.svc.inbox._wake.wait

    def wait(delay):
        if delay == 0.5:  # idle inbox
            return real_wait(delay)
        waits.append(delay)
        now[0] += delay
        return False

    monkeypatch.setattr(side.svc.inbox._wake, "wait", wait)
    side.client._transport = transport
    side.accept(side.event("/ferry plan"))
    side.svc.inbox.start()
    side.settle()
    assert waits == [60, 120]
    assert [at - NOW for at, url in calls if "/versions" in url] == [0, 60, 180]
    assert next(at for at, url in calls if "/notes" in url) == NOW + 180
    assert [j.action for j in side.svc.jobs.queue] == ["plan"]


def on_change(event, number):
    name, raw = event
    body = json.loads(raw)
    if name == "Note Hook":
        body["merge_request"]["iid"] = number
    elif name == "Merge Request Hook":
        body["object_attributes"]["iid"] = number
    elif name == "issue_comment":
        body["issue"]["number"] = number
    else:
        body["number"] = body["pull_request"]["number"] = number
    return name, json.dumps(body).encode()


def test_pending_expiry_notice_isolated_across_restart(side):
    now = [NOW]
    unavailable = [True]
    count = []
    event = side.event("/ferry plan")
    side.accept(event)
    close = side.event("closed")
    side.accept(close)  # same change: must not jump the expired command after restart
    side.accept(on_change(side.event("closed"), 2))  # different change, already durable
    plan = on_change(side.event("opened"), 3)

    def install():
        svc = side.svc
        svc.clock = lambda: now[0]
        original = side.client._transport
        notes = f"{GL_MR}/notes" if side.gitlab else f"{R}/issues/1/comments"

        def transport(method, url, headers, data):
            if method == "POST" and url.endswith(notes):
                count.append(now[0])
                if unavailable[0]:
                    return 500, b'{}'
            if side.gitlab and method == "GET" and url.endswith(GL_MR[:-1] + "3"):
                return original(method, url[:-1] + "1", headers, data)
            reply = original(method, url, headers, data)
            if method == "GET" and url.split("?")[0].endswith(notes):
                rows = json.loads(reply[1])
                return reply[0], json.dumps([{"id": 99, "body": "orphan", "user": None, "author": None}, *rows]).encode()
            return reply

        side.client._transport = transport

    now[0] += 601
    install()
    side.svc.inbox.start()
    assert until(lambda: count and [(j.action, j.pr) for j in side.svc.jobs.queue] == [("unlock", 2)])
    assert [(r["do"], r["pr"]) for _, r in side.svc.state.intake_rows()] == [("comment", 1), ("close", 1)]
    side.svc.stopping.set()
    side.svc.inbox.join()
    side.restart(recover=False)
    install()
    side.svc.recover_unlocks()
    side.svc.inbox.recover()
    assert until(lambda: len(count) >= 2)
    assert [(j.action, j.pr) for j in side.svc._left] == [("unlock", 2)]
    # New webhook at the current fake time: an unrelated plan can be accepted and queued now.
    stamp = datetime.fromtimestamp(now[0], timezone.utc).isoformat()
    name, raw = plan
    body = json.loads(raw)
    (body["object_attributes"] if side.gitlab else body["pull_request"])["updated_at"] = stamp
    with serving(side.svc) as httpd:
        assert side.post(httpd, (name, json.dumps(body).encode())) == (202, "received")
        assert until(lambda: [(j.action, j.pr) for j in side.svc.jobs.queue] == [("plan", 3)], 2)
    unavailable[0] = False
    side.settle()
    [notice] = side.said
    assert "didn't run" in notice["body"]
    assert [(j.action, j.pr) for j in side.svc._left] == [("unlock", 2), ("unlock", 1)]
    assert not side.svc.state.intake_rows()


def test_twenty_pending_notices_do_not_delay_a_plan(side, monkeypatch):
    from collections import Counter

    now = [NOW]
    attempts = Counter()
    svc = side.svc
    svc.clock = lambda: now[0]
    post_note = svc.vcs.post_note
    list_notes = svc.vcs.list_notes

    def post(number, text):
        if number != 1:
            attempts[number, now[0]] += 1
            error = type("RateLimit", (Exception,), {"status": 429})
            raise error()
        return post_note(number, text)

    monkeypatch.setattr(svc.vcs, "post_note", post)
    monkeypatch.setattr(svc.vcs, "list_notes", lambda n: [] if n != 1 else list_notes(n))

    with serving(svc) as httpd:
        for number in range(2, 22):
            assert side.post(httpd, on_change(side.event("/ferry plan", "mallory"), number)) == (202, "received")
        assert until(lambda: len(attempts) == 20)
        assert side.post(httpd, side.event("/ferry plan")) == (202, "received")
        assert until(lambda: [(j.action, j.pr) for j in svc.jobs.queue] == [("plan", 1)], 2)
        now[0] += 60
        with svc.inbox._wake:
            svc.inbox._wake.notify()
        assert until(lambda: len(attempts) == 40)
        started = time.monotonic()
        svc.stopping.set()
        svc.inbox.join()
        assert time.monotonic() - started < 0.5
    assert attempts == {(pr, at): 1 for pr in range(2, 22) for at in (NOW, NOW + 60)}


def test_changeless_events_share_a_fifo_lane(side):
    from ferry.intake import Item

    inbox = side.svc.inbox
    now = [NOW]
    side.svc.clock = lambda: now[0]
    items = [Item(1, {"pr": 1, "retry_at": NOW + 120}),
             Item(2, {"retry_at": NOW + 60}), Item(3, {"pr": 0}), Item(4, {"pr": 2})]
    with inbox._wake:
        inbox._items.extend(items)
        assert inbox._ready() == (items[3], None)
        inbox._items.remove(items[3])
        assert inbox._ready() == (None, 60)
        now[0] += 60
        assert inbox._ready() == (items[1], None)
        inbox._items.remove(items[1])
        assert inbox._ready() == (items[2], None)


def hanging_comments(side, monkeypatch, *, limit, hold=None):
    """Advance only the worker's clock as a hung comment times out; record every intake try."""
    from types import SimpleNamespace

    from ferry import intake

    svc = side.svc
    now = 100.0
    tries = []
    entered, release = threading.Event(), threading.Event()
    post_note, list_notes = svc.vcs.post_note, svc.vcs.list_notes
    deal = svc.inbox._deal

    def post(number, text):
        nonlocal now
        if number == 1:
            return post_note(number, text)
        if len(tries) == hold:
            entered.set()
            release.wait(10)
        now += 2 * svc.inbox.RETRY_SECONDS
        raise TimeoutError("read timed out")

    def record(item, background):
        tries.append((item.row["pr"], item.row["do"]))
        try:
            return deal(item, background)
        finally:
            if len(tries) >= limit:
                svc.stopping.set()

    monkeypatch.setattr(intake, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(svc.inbox, "_deal", record)
    monkeypatch.setattr(svc.vcs, "post_note", post)
    monkeypatch.setattr(svc.vcs, "list_notes", lambda n: [] if n != 1 else list_notes(n))
    return tries, entered, release


@pytest.mark.parametrize("stuck", [2, 20])
@pytest.mark.parametrize("what,action,todo", [("/ferry plan", "plan", "comment"), ("closed", "unlock", "close")])
@pytest.mark.parametrize("arrival", ["during_first", "during_last"])
def test_fresh_webhook_takes_its_turn_ahead_of_hanging_retries(side, monkeypatch, stuck, what, action, todo, arrival):
    tries, entered, release = hanging_comments(
        side, monkeypatch, limit=stuck + 1, hold=1 if arrival == "during_first" else stuck,
    )
    for number in range(2, stuck + 2):
        side.accept(on_change(side.event("/ferry plan", "mallory"), number))
    svc = side.svc
    with serving(svc) as httpd:
        svc.inbox.start()
        try:
            assert entered.wait(5), tries
            assert side.post(httpd, side.event(what)) == (202, "received")
        finally:
            release.set()
        assert svc.stopping.wait(5), tries
        svc.inbox.join()
    assert tries == [(n, "comment") for n in range(2, stuck + 2)] + [(1, todo)]
    assert [(job.action, job.pr) for job in svc.jobs.queue] == [(action, 1)]


def test_hanging_retries_take_turns_without_reordering_one_change(side, monkeypatch):
    tries, _, _ = hanging_comments(side, monkeypatch, limit=6)
    for number in (2, 3, 4):
        side.accept(on_change(side.event("/ferry plan", "mallory"), number))
    side.accept(on_change(side.event("closed"), 2))
    svc = side.svc
    svc.inbox.start()
    assert svc.stopping.wait(5), tries
    svc.inbox.join()

    assert tries == [(n, "comment") for n in (2, 3, 4, 2, 3, 4)]
    assert [(row["pr"], row["do"]) for _, row in svc.state.intake_rows()] == [
        (2, "comment"), (3, "comment"), (4, "comment"), (2, "close"),
    ]


@pytest.mark.parametrize("restart", [False, True])
def test_failed_cleanup_forgets_delivery_on_retry(side, monkeypatch, restart):
    event = side.event("/ferry plan")
    headers = side.headers(event)
    side.accept(event)
    svc = side.svc
    drop = svc.state.intake_drop
    failed = []

    def unavailable(*args):
        raise RuntimeError("change lookup failed")

    def fail_once(row_id, forget=()):
        if not failed:
            assert forget
            failed.append(row_id)
            if restart:
                svc.stopping.set()
            raise OSError("first cleanup failed")
        drop(row_id, forget)

    with monkeypatch.context() as m:
        m.setattr(svc.vcs, "get_change_request", unavailable)
        m.setattr(svc.state, "intake_drop", fail_once)
        svc.inbox.start()
        assert until(lambda: failed)
        if restart:
            svc.inbox.join()
        else:
            assert until(lambda: not svc.state.intake_rows())
    if restart:
        side.restart()
        assert until(lambda: not side.svc.state.intake_rows())
    assert side.svc.jobs.empty()
    assert side.svc.receive(headers, event[1], background=True) == (202, "received")
    side.settle()
    assert side.svc.jobs.qsize() == 1
    assert side.svc.receive(headers, event[1], background=True) == (200, "duplicate delivery")


@pytest.mark.parametrize("what", ["/ferry plan", "opened", "closed"])
@pytest.mark.parametrize("age,wait,legacy", [(9, 2, False), (1, 8, False), (9, 2, True)])
def test_event_age_in_the_inbox(side, what, age, wait, legacy):
    now = [NOW]
    side.svc.clock = lambda: now[0]
    stamp = datetime.fromtimestamp(NOW - age * 60, timezone.utc).isoformat()
    args = {"at": stamp}
    if what == "/ferry plan":
        args["updated"] = NOW_ISO  # the oldest of the two comment stamps is the age
    command = f"/ferry plan --sha {side.w.sha[:12]}" if what == "/ferry plan" else what
    side.accept(side.event(command, **args))
    if legacy:
        [(row_id, row)] = side.svc.state.intake_rows()
        row.pop("event_at", None)
        side.svc.state.intake_set(row_id, row)
    now[0] += wait * 60
    side.at(datetime.fromtimestamp(now[0], timezone.utc).isoformat())
    if what == "closed":
        now[0] += 3600
        side.restart()
        assert len(side.svc._left) == 1 and side.svc._left[0].action == "unlock"
    else:
        side.restart()
        if age + wait > 10 and not legacy:
            assert side.svc.jobs.empty()
            [notice] = side.bodies()
            assert "didn't run: the event was 11 minutes old" in notice
            side.restart()
            assert side.bodies() == [notice]
        else:
            assert [action for action, _, _ in side.queued()] == ["plan"]
