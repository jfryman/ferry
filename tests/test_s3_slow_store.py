"""A store that is slow but healthy: ferry has to work with it, not refuse everything.

A code host sends ferry's own comments back as events. ferry edits its comment ("running") right before an
apply starts, so that event's delivery key is being saved while the apply looks whether it may start. A request
under way says nothing against a start. One that failed does."""
import http.client
import json
import threading
import time
from types import SimpleNamespace

import pytest

import ferry.service
from ferry.runner import RunNotStarted, RunRequest
from ferry.runs import Runs
from ferry.s3state import Away, Fenced, Receipt
from ferry.s3store import AccessDenied
from ferry.service import Job
from test_catchup import applied
from test_gitlab_service import SECRET as TOKEN
from test_restart import Restartable, kind  # noqa: F401
from test_runs import api, signer  # noqa: F401
from test_s3serve import initialized, owner
from test_s3state import Clock
from test_s3serve_audit import AuditS3, configure
from test_service import BOT, World, clean_run, sign

ME = "ferry-bot"  # GitLab's name for ferry in the events


class SlowS3(AuditS3):
    """Every answer comes later: `reading` seconds for what only asks, `saving` for a save. And saves of one
    object stay under way until the gate opens."""
    reading = saving = 0.0
    held, denied = None, False

    def __init__(self):
        super().__init__()
        self.gate, self.inside = threading.Event(), threading.Event()

    def get(self, key):
        time.sleep(self.reading)
        return super().get(key)

    def versions(self, key):
        time.sleep(self.reading)
        return super().versions(key)

    def versioning(self):
        time.sleep(self.reading)
        return super().versioning()

    def hold(self, key):
        self.inside.clear()
        self.gate.clear()
        self.held = key

    def _send(self, save):
        if self.denied and save.key in ("state", "lease"):
            raise AccessDenied(save, 403, "InvalidAccessKeyId")
        if save.key == self.held:
            self.inside.set()
            self.gate.wait(20)
        time.sleep(self.saving)
        return super()._send(save)

    def retry(self, save):
        return self._send(save) if self.denied else super().retry(save)


class Served(Restartable):
    """The real serve() on a slow store, with pages, statuses, and a code host that sends events over HTTP."""
    way = 0.05  # from ferry's call to the event it causes

    def __init__(self, kind, repo, tmp_path, monkeypatch, runs=None):
        super().__init__(kind, repo, tmp_path, runs=runs or [clean_run() for _ in range(4)])
        self.store, self.answers, self.threads = SlowS3(), [], []
        self.current = configure(self.w, self.store)
        self.current.pause = lambda: time.sleep(.05)
        svc = self.svc
        svc.settings.job_timeout_minutes = 1
        svc._inventories = ("homelab",)
        svc.scan_changes = lambda: True
        for name in ("_post", "_edit"):
            self.echo(name)
        started, real = threading.Event(), ferry.service.BoundedHTTPServer

        def server(*args, **kwargs):
            self.http = real(*args, **kwargs)
            started.set()
            return self.http
        monkeypatch.setattr(ferry.service, "BoundedHTTPServer", server)
        self.error = None
        self.serving = threading.Thread(target=self._serve, daemon=True)
        self.serving.start()
        assert started.wait(10)
        self.until(lambda: self.get("/readyz") == 200 and not svc.standby)

    def _serve(self):
        try:
            ferry.service.serve(self.svc, "127.0.0.1", 0)
        except BaseException as error:  # noqa: BLE001 - the test reads it
            self.error = error

    def echo(self, name):
        """What ferry writes on the change comes back as an event, as both code hosts do it."""
        real = getattr(self.w, name)

        def wrapped(*args):
            answer = real(*args)
            if answer[0] < 300:
                event = self.event(answer[1]["body"], me=True)
                if self.gitlab:
                    event["object_attributes"]["action"] = "create" if name == "_post" else "update"
                else:
                    event["action"] = "created" if name == "_post" else "edited"
                self.later(self.way, lambda: self.send(event))
            return answer
        setattr(self.w, name, wrapped)

    def later(self, seconds, what):
        def run():
            time.sleep(seconds)
            try:
                what()
            except OSError:
                pass  # ferry has stopped
        thread = threading.Thread(target=run, daemon=True)
        self.threads.append(thread)
        thread.start()

    def event(self, text, me=False):
        if self.gitlab:
            return self.w.note_event(text, user=ME if me else self.first)
        return self.w.comment_event(text, user=BOT if me else self.first)

    def send(self, payload):
        """One webhook over HTTP; its status, and how long the answer took."""
        self.w._n = getattr(self.w, "_n", 0) + 1
        body = json.dumps({**payload, "_seq": self.w._n}).encode()
        headers = ({"X-Gitlab-Event": "Note Hook", "X-Gitlab-Token": TOKEN.decode(),
                    "X-Gitlab-Event-UUID": f"uuid-{self.w._n}"} if self.gitlab else
                   {"X-GitHub-Event": "issue_comment", "X-GitHub-Delivery": f"delivery-{self.w._n}",
                    "X-Hub-Signature-256": sign(body)})
        began = time.monotonic()
        status = self.request("POST", "/webhook", body, {**headers, "Content-Type": "application/json"})
        self.answers.append((status, time.monotonic() - began))
        return status

    def request(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.http.server_address[1], timeout=30)
        try:
            c.request(method, path, body, headers or {})
            r = c.getresponse()
            r.read()
            return r.status
        finally:
            c.close()

    def get(self, path):
        return self.request("GET", path)

    @staticmethod
    def until(what, seconds=60):
        end = time.monotonic() + seconds
        while not what():
            assert time.monotonic() < end, "it never came"
            time.sleep(.02)

    def slow(self, reads, writes):
        self.store.reading, self.store.saving = reads, writes

    def do(self, command):
        """A comment, and the job it asks for: whether Ansible ran for it, and what the change was told."""
        ran, said = len(self.runner.requests), len(self.said)
        jobs = len(self.svc.state.jobs())
        assert self.send(self.event(command)) == 202
        self.until(lambda: len(self.svc.state.jobs()) > jobs and self.svc._active is None)
        return len(self.runner.requests) - ran, "\n".join(self.bodies()[said:])

    def close(self):
        self.slow(0, 0)
        self.svc.stopping.set()
        self.http.stop()
        self.serving.join(30)
        assert not self.serving.is_alive()


@pytest.fixture
def served(kind, repo, tmp_path, monkeypatch):  # noqa: F811
    world = Served(kind, repo, tmp_path, monkeypatch)
    yield world
    world.close()


def test_an_apply_starts_while_the_event_of_its_own_comment_is_saved(served):
    assert served.do("/ferry plan homelab")[0] == 1
    served.approve()
    served.slow(.15, .3)
    ran, told = served.do("/ferry apply homelab")
    assert ran == 1 and "applied" in told, told
    assert {status for status, _ in served.answers} == {202}


def successor(service, objects):
    """Another copy, on what S3 had at some moment; what it says about an apply on the inventory."""
    store, clock = SlowS3(), Clock()
    store.objects = objects
    current = owner(store, clock)
    assert not current.claim()
    clock.now += 61
    assert current.claim()
    try:
        svc = type(service)(settings=service.settings, vcs=service.vcs, locks=current.locks, workspace=service.workspace,
                            secret=service.secret, runner_factory=service.runner_factory, clock=service.clock,
                            state=current.state)
        current.recovered(svc)
        svc.inventory_blocks.recover(startup=True)
        return svc.inventory_blocks.refusal("homelab")
    finally:
        current.release()


@pytest.mark.parametrize("action", ["plan", "drift", "catchup"])
def test_a_copy_that_dies_at_a_start_leaves_a_block_while_a_save_hangs(served, action):
    """What S3 has at a start was confirmed before it: the lock and the row of just this run. Another save may
    hang meanwhile; the next copy makes the block without it."""
    svc, current, store, run, start = served.svc, served.current, served.store, served.runner.run, served.current.start
    svc.settings.drift_write_report = True
    left, hanging = [], []

    def guard(request, *args, **kwargs):
        if request.check:  # an apply needs a save of its own, so there none can hang
            hanging.append(under_way(current, store, "state"))
        return start(request, *args, **kwargs)

    def ran(request):
        try:
            assert not request.check or hanging[-1].is_alive()
            left.append(dict(store.objects))
        finally:
            store.gate.set()
        return run(request)
    current.start, served.runner.run = guard, ran
    if action == "plan":
        served.do("/ferry plan homelab")
    else:
        svc.locks.release_all(1)
        if action == "catchup":
            svc.state.applied_put("homelab", {"history": [dict(
                sha=svc.workspace.main("main")[1], pr=1, at=svc.clock() - 9, tree=None)]})
            svc.state.defer_put(dict(inventory="homelab", host="ntp-1", pr=1, sha=served.w.sha, run_id=None, reasons=[],
                                     until=None, since=svc.clock(), state="pending", next_check=0, checks=0))
        served.runner.queue[:] = [applied("ntp-1"), applied("ntp-1")]
        svc.jobs.put(Job(action, inventory="homelab") if action == "catchup" else Job(action))
        served.until(lambda: len(left) == 2)
        served.until(lambda: svc._active is None)
    assert len(left) == (1 if action == "plan" else 2)
    kinds = {"plan": ["plan"], "drift": ["drift run", "drift run"], "catchup": ["catch-up", "apply"]}[action]
    for objects, kind in zip(left, kinds):
        assert f"blocked after a cut-off {kind}" in (successor(svc, objects) or "no block")


def test_readiness_pauses_for_a_failed_save_and_not_for_a_slow_one(served):
    saving = under_way(served.current, served.store, "state")
    assert served.get("/readyz") == 200 and served.current.ready()
    served.store.gate.set()
    saving.join(5)
    served.store.fault = "before"
    assert served.send(served.event("looks good to me")) == 503
    assert served.get("/readyz") == 503 and not served.current.ready()
    served.current.remote._renew_at = 0  # else its time comes within ten seconds
    served.until(lambda: served.get("/readyz") == 200)


@pytest.fixture
def held():
    store = SlowS3()
    initialized(store)
    current = owner(store)
    assert current.claim()
    yield current, store
    store.denied, store.saving = False, 0
    store.gate.set()
    if current.failure:  # nothing to give back
        current.claimed = False
    current.release()


def aside(what):
    """Run `what` in a thread; (the thread, what became of it)."""
    ended = []

    def run():
        try:
            ended.append(what())
        except BaseException as error:  # noqa: BLE001 - the test reads it
            ended.append(error)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, ended


def under_way(current, store, key):
    store.hold(key)
    save = (lambda: current.state.saw_pusher(1, "unrelated-user", 1.0)) if key == "state" else current.remote.renew
    thread, ended = aside(save)
    assert store.inside.wait(5)
    return thread


@pytest.mark.parametrize("key", ["state", "lease"])
def test_a_request_under_way_is_no_reason_to_refuse(held, key):
    current, store = held
    execution, request = running(current), APPLY()
    under_way(current, store, key)
    assert current.ready() and current.accepting()
    current.require_ready()
    current.start(RunRequest("site.yml", "inventory"), refusal=lambda: None)
    current.start(request, execution, refusal=lambda: None)
    assert request.latest_start == execution["receipt"].started + current.remote.START_WINDOW


@pytest.mark.parametrize("key", ["state", "lease"])
@pytest.mark.parametrize("fault", ["before", "late"])
def test_a_failed_one_refuses_until_it_is_mended(held, key, fault):
    current, store = held
    current.remote.RENEW = .5
    store.fault = fault
    if key == "state":
        with pytest.raises(Away):
            current.state.saw_pusher(1, "unrelated-user", 1.0)
    else:
        current.remote._renew_at = 0  # its thread is next
        Served.until(lambda: current.unavailable, 5)
    with pytest.raises(RunNotStarted, match="S3 didn't answer, or didn't take a save; nothing started"):
        current.require_ready()
    current.remote._renew_at = 0
    Served.until(lambda: current.hindrance() is None, 5)
    current.require_ready()


NEVER = {
    "taken over": (lambda c, s: setattr(c, "failure", Fenced()), "lost its ownership"),
    "lease over": (lambda c, s: (setattr(c, "failure_note", "x"), setattr(c, "failure", Fenced())), "ran out"),
    "standby": (lambda c, s: setattr(c, "claimed", False), "is a standby"),
    "releasing": (lambda c, s: setattr(c.remote, "_releasing", True), "is stopping"),
    "versions": (lambda c, s: setattr(c.remote, "_versioning_blocked", True), "versioning was turned on"),
    "versions unread": (lambda c, s: setattr(c.remote, "_versioning_off_at", c.remote.clock() - 301), "five minutes"),
    "keeps versions": (lambda c, s: c.away("versioning"), "seems to keep versions"),
    "key refused": (lambda c, s: c.away("denied"), "refuses ferry's key"),
    "versions, and away": (lambda c, s: (setattr(c.remote, "_versioning_blocked", True), c.away()), "versioning was"),
    "versions, switches unread": (lambda c, s: (setattr(c.remote, "_versioning_blocked", True),
                                               setattr(c, "switch_values", None)), "versioning was"),
    "switches unread": (lambda c, s: setattr(c, "switch_values", None), "haven't been read yet"),
}


@pytest.mark.parametrize("why", NEVER)
def test_a_refusal_names_its_reason_and_the_log_the_fields(held, caplog, why):
    current, store = held
    break_it, words = NEVER[why]
    break_it(current, store)
    with pytest.raises(RunNotStarted) as refused:
        current.require_ready()
    assert words in str(refused.value) and str(refused.value).endswith("; nothing started")
    [line] = [r.getMessage() for r in caplog.records if "start refused" in r.getMessage()]
    assert words in line and "'state_pending': False" in line and "'valid_for': " in line
    current.claimed, current.remote._releasing = True, False


@pytest.mark.parametrize("whose", ["save", "renewal"])
def test_a_store_that_refuses_the_key_is_named(held, whose):
    current, store = held
    store.denied = True
    if whose == "save":
        with pytest.raises(Away):
            current.state.saw_pusher(1, "unrelated-user", 1.0)
    else:
        current.remote._renew_at = 0
        Served.until(lambda: current.unavailable, 5)
    with pytest.raises(RunNotStarted, match="S3 refuses ferry's key; nothing started"):
        current.require_ready()


def APPLY():
    return RunRequest("site.yml", "inventory", check=False)


def running(current):
    current.state.safety_put("running", "r1", {"run_id": "r1"})
    return {"receipt": current.receipt}


def stale(current):
    return {"receipt": Receipt(current.remote, current.remote.epoch, current.remote.clock() - 9, 1)}


def test_the_last_check_looks_at_the_switches_in_each_round(held):
    current, store = held
    answers = [None, "applies are disabled on this ferry"]
    with pytest.raises(RunNotStarted, match="applies are disabled"):
        current.start(APPLY(), stale(current), refusal=lambda: answers.pop(0))
    assert answers == []


@pytest.mark.parametrize("key", ["state", "lease"])
def test_an_active_apply_can_start_after_a_renewal_or_save_that_hung(held, key, repo, tmp_path):
    current, store = held
    svc = World(repo, tmp_path / "world").svc
    svc.state, svc.locks, svc.standby = current.state, current.locks, False
    store.hold(key)
    checking, ended = aside(lambda: svc._start_guard(APPLY(), stale(current)))
    assert store.inside.wait(5)
    svc.stopping.set()
    store.gate.set()
    checking.join(5)
    assert not checking.is_alive() and ended == [None]


def test_an_active_plan_can_start_during_shutdown(held, repo, tmp_path):
    current, store = held
    svc = World(repo, tmp_path / "world").svc
    svc.state, svc.locks, svc.standby = current.state, current.locks, False
    plan = RunRequest("site.yml", "inventory", check=True)
    current.switch_values = {**current.switch_values, "apply": {"on": False, "reason": "frozen", "time": 0}}
    svc._start_guard(plan)  # the apply switch is not a plan's
    svc.stopping.set()
    svc._start_guard(plan)


@pytest.mark.parametrize("fault", ["renewal", "save"])
def test_a_round_that_fails_refuses_with_its_reason(held, fault):
    current, store = held
    if fault == "renewal":
        store.fault = "before"
    else:
        renew = current.remote.renew
        current.remote.renew = lambda: (renew(), setattr(store, "fault", "before"))
    began, writes = time.monotonic(), len(store.writes)
    with pytest.raises(RunNotStarted, match="S3 didn't answer"):
        current.start(APPLY(), stale(current), refusal=lambda: None)
    assert time.monotonic() - began < 1 and len(store.writes) - writes == (1 if fault == "renewal" else 2)


def test_no_round_is_tried_when_none_can_help(held):
    current, store = held
    execution = stale(current)
    current.remote._versioning_blocked = True
    writes = len(store.writes)
    with pytest.raises(RunNotStarted, match="versioning was turned on"):
        current.start(APPLY(), execution, refusal=lambda: None)
    assert len(store.writes) == writes


def test_a_store_too_slow_for_the_window_is_said(held):
    current, store = held
    current.remote.START_WINDOW, looks = .1, []
    with pytest.raises(RunNotStarted, match="S3 is too slow.*nothing started"):
        current.start(APPLY(), running(current), refusal=lambda: looks.append(1) or time.sleep(.15))
    assert len(looks) == 3


def test_a_hard_refusal_that_heals_still_names_why_the_guard_stopped(held, monkeypatch):
    current, store = held
    reasons = iter(["denied", None])
    monkeypatch.setattr(current, "hindrance", lambda: next(reasons))
    writes = len(store.writes)
    with pytest.raises(RunNotStarted, match="S3 refuses ferry's key"):
        current.start(APPLY(), stale(current), refusal=lambda: None)
    assert len(store.writes) == writes


@pytest.mark.parametrize("why", ["stop", "own lease", "taken over", "key refused", "versions"])
@pytest.mark.parametrize("step", ["signing", "answering"])
def test_an_operators_run_asks_once_more_after_its_slow_look(repo, tmp_path, monkeypatch, signer, step, why):  # noqa: F811
    """No certificate, and no credentials, for a run that something has overtaken while S3 was asked."""
    w = api.__wrapped__(SimpleNamespace(param="webhook"), repo, tmp_path, monkeypatch, signer)
    store = SlowS3()
    current = configure(w, store)
    w.svc.runs = Runs(w.svc, w.svc.runs.verifier)
    w.svc.runs.initialize()
    look, looks = current.refresh_switches, []

    def slow_look():
        values = look()
        looks.append(1)
        if len(looks) == (1 if step == "signing" else 2):  # while the answer was on its way
            if why == "stop":
                w.svc.stopping.set()
            elif why == "own lease":
                w.now += 61
            elif why == "key refused":
                store.denied = True
                with pytest.raises(Away):
                    current.remote.renew()
                current.away("denied")
            else:
                NEVER[why][0](current, store)
        return values
    current.refresh_switches = slow_look
    try:
        status, answer = w.request()
        assert status == 503, answer
        if why in ("stop", "own lease"):
            assert ("stopping" if why == "stop" else "lease expired") in answer["error"]
            assert w.svc.locks.get("homelab") is None
        assert w.bao.sign_ssh_key.call_count == (step == "answering")
    finally:
        store.denied = False
        if current.failure:
            current.claimed = False
        current.release()


@pytest.mark.parametrize("during_save", [False, True])
@pytest.mark.parametrize("action", ["plan", "apply", "catchup", "drift"])
def test_shutdown_finishes_the_running_job_but_not_the_queue(kind, repo, tmp_path, monkeypatch, action, during_save):
    from test_plan_playbook import affected_both

    if action in ("plan", "apply"):
        (repo / "users.yml").write_text("- name: Users\n  hosts: printers\n  roles: [unused]\n")
        cfg = repo / "ferry.yaml"
        cfg.write_text("playbooks:\n  - {name: site, path: site.yml}\n  - {name: users, path: users.yml}\n"
                       + cfg.read_text())
    world = Served(kind, repo, tmp_path, monkeypatch)
    svc, store = world.svc, world.store
    try:
        if action in ("plan", "apply"):
            affected_both(world)
        if action == "apply":
            assert world.do("/ferry plan")[0] == 2
            world.approve()
        if action == "catchup":
            svc.state.applied_put("homelab", {"history": [dict(
                sha=svc.workspace.main("main")[1], pr=1, at=svc.clock() - 9, tree=None)]})
            svc.state.defer_put(dict(inventory="homelab", host="ntp-1", pr=1, sha=world.w.sha, run_id=None,
                                     reasons=[], until=None, since=svc.clock(), state="pending", next_check=0, checks=0))
            world.runner.queue[:] = [applied("ntp-1"), applied("ntp-1")]
        if action == "drift":
            svc.settings.drift_write_report = True
        original = world.runner.run
        requests = []
        queued = Job("drift")
        def run(request):
            requests.append(request)
            if len(requests) == 1:
                svc.jobs.put_nowait(queued)
                hanging = under_way(world.current, store, "state") if during_save else None
                try:
                    svc.stopping.set()
                finally:
                    store.held = None
                    store.gate.set()
                    if hanging:
                        hanging.join(5)
                        assert not hanging.is_alive()
            return original(request)
        world.runner.run = run
        if action in ("plan", "apply"):
            ran, told = world.do("/ferry " + action)
            assert ran == 2, told
            assert [r.playbook for r in requests] == ["site.yml", "users.yml"]
        else:
            svc.jobs.put(Job(action, inventory="homelab") if action == "catchup" else Job(action))
            world.until(lambda: svc.stopping.is_set() and svc._active is None, seconds=10)
        assert len(requests) == 2
        assert [r.check for r in requests] == {
            "plan": [True, True], "apply": [False, False], "catchup": [True, False], "drift": [True, False],
        }[action]
        assert svc.jobs.get_nowait() is queued
    finally:
        world.close()
