"""A store that is slow but healthy: ferry has to work with it, not refuse everything.

A code host sends ferry's own comments back as events. ferry edits its comment ("running") right before an
apply starts, so that event's delivery key is being saved while the apply looks whether it may start."""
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
from test_gitlab_service import SECRET as TOKEN
from test_restart import Restartable, kind  # noqa: F401
from test_runs import api, signer  # noqa: F401
from test_s3serve import initialized, owner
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


@pytest.mark.parametrize("check", ["first", "last"])
def test_while_an_apply_waits_everything_else_goes_on_and_a_stop_ends_it(served, check):
    """The wait holds none of ferry's locks: a webhook, /readyz, saves and the renewal need them."""
    svc, current = served.svc, served.current
    assert served.do("/ferry plan homelab")[0] == 1
    served.approve()
    ran, said = len(served.runner.requests), len(served.said)
    name = "require_ready" if check == "first" else "start"
    waiting, real = threading.Event(), getattr(current, name)

    def checked(*args, **kwargs):
        served.store.hold("lease")
        threading.Thread(target=current.remote.renew, daemon=True).start()
        assert served.store.inside.wait(5)
        waiting.set()
        return real(*args, **kwargs)
    setattr(current, name, checked)
    try:
        assert served.send(served.event("/ferry apply homelab")) == 202
        assert waiting.wait(20)
        time.sleep(.3)
        for part in (svc, svc.inventory_blocks, current, svc.audit.store):
            for name, lock in vars(part).items():
                if isinstance(lock, (type(threading.Lock()), type(threading.RLock()))):
                    assert lock.acquire(timeout=2), (type(part).__name__, name)
                    lock.release()
        assert served.get("/readyz") == 200
        assert served.send(served.event("looks good to me")) == 202
        assert svc._active is not None and len(served.runner.requests) == ran
        svc.stopping.set()
        served.until(lambda: svc._active is None, 3)
        told = "\n".join(served.bodies()[said:])
        assert "ferry is stopping; nothing started" in told and len(served.runner.requests) == ran, told
    finally:
        served.store.gate.set()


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
    save = (lambda: current.state.saw_pusher(1, "james", 1.0)) if key == "state" else current.remote.renew
    thread, ended = aside(save)
    assert store.inside.wait(5)
    return thread


@pytest.mark.parametrize("key", ["state", "lease"])
def test_a_start_waits_until_a_save_or_a_renewal_is_through(held, key):
    current, store = held
    saving = under_way(current, store, key)
    waiting, ended = aside(current.require_ready)
    waiting.join(.4)
    assert waiting.is_alive() and current.accepting()
    if key == "state":
        current.remote.renew()  # the renewal goes on, and so do saves in the other case
    else:
        current.state.saw_pusher(1, "pip", 1.0)
    assert waiting.is_alive()
    store.gate.set()
    waiting.join(5)
    saving.join(5)
    assert ended == [None]


def test_a_start_waits_until_a_failed_save_is_mended(held):
    """A lost answer closes the start until the next renewal and the recovery's save; both come by themselves."""
    current, store = held
    current.remote.RENEW, current.remote._renew_at = .5, 0
    store.fault = "before"
    with pytest.raises(Away):
        current.state.saw_pusher(1, "james", 1.0)
    assert current.hindrance() == "unavailable" and current.remote._deadline == 0
    current.require_ready()
    assert current.ready()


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
    "halted": (lambda c, s: s.halt.append("applies are disabled on this ferry"), "applies are disabled"),
}


@pytest.mark.parametrize("when", ["before", "during"])
@pytest.mark.parametrize("why", NEVER)
def test_what_does_not_end_by_itself_is_refused_at_once(held, why, when):
    current, store = held
    break_it, words = NEVER[why]
    store.halt = []
    under_way(current, store, "lease")
    if when == "before":
        break_it(current, store)
    waiting, ended = aside(lambda: current.require_ready(halted=lambda: store.halt and store.halt[0]))
    if when == "during":
        waiting.join(.3)
        assert waiting.is_alive()
        break_it(current, store)
    waiting.join(1)
    assert len(ended) == 1 and isinstance(ended[0], RunNotStarted)
    assert words in str(ended[0]) and str(ended[0]).endswith("; nothing started"), ended
    current.claimed, current.remote._releasing = True, False


def test_a_store_that_refuses_the_key_is_refused_at_once(held):
    current, store = held
    store.denied = True
    with pytest.raises(Away):
        current.state.saw_pusher(1, "james", 1.0)
    began = time.monotonic()
    with pytest.raises(RunNotStarted, match="S3 refuses ferry's key; nothing started"):
        current.require_ready()
    current.state.persistence.receipt = receipt = Receipt(current.remote, current.remote.epoch, -9, 1)
    with pytest.raises(RunNotStarted, match="S3 refuses ferry's key; nothing started"):
        current.start(APPLY(), {"receipt": receipt}, refusal=lambda: None)
    assert time.monotonic() - began < 1


def test_a_renewal_that_is_refused_the_key_says_so(held):
    current, store = held
    store.denied, current.remote._renew_at = True, 0  # its thread is next
    Served.until(lambda: current.unavailable, 5)
    with pytest.raises(RunNotStarted, match="S3 refuses ferry's key; nothing started"):
        current.require_ready()


def test_the_last_check_saves_nothing_when_no_round_can_help(held):
    current, store = held
    execution = running(current)
    current.remote._versioning_blocked = True
    writes = len(store.writes)
    with pytest.raises(RunNotStarted, match="versioning was turned on"):
        current.start(APPLY(), execution, refusal=lambda: None)
    assert len(store.writes) == writes


def test_the_wait_ends_and_says_what_it_waited_for(held, caplog):
    current, store = held
    current.START_WAIT = 1.1
    under_way(current, store, "state")
    began = time.monotonic()
    with pytest.raises(RunNotStarted) as refused:
        current.require_ready()
    assert 1 < time.monotonic() - began < 2
    assert str(refused.value) == "ferry's state is still being saved to S3 (waited 1 seconds); nothing started"
    [line] = [r.getMessage() for r in caplog.records if "start refused" in r.getMessage()]
    assert "(state_pending)" in line and "'state_pending': True" in line and "'lease_pending': False" in line


def test_a_steady_stream_of_saves_hides_no_gap(held):
    """Many webhooks at once: one save follows the other, and each gap is a few milliseconds."""
    current, store = held
    store.saving, stop = .2, threading.Event()

    def webhooks(number):
        while not stop.is_set():
            current.state.saw_pusher(number, "james", time.monotonic())
    threads = [threading.Thread(target=webhooks, args=(n,), daemon=True) for n in range(4)]
    current.START_WAIT = 1.5
    try:
        for thread in threads:
            thread.start()
        for _ in range(5):
            time.sleep(.1)
            current.require_ready()
    finally:
        stop.set()
        for thread in threads:
            thread.join(10)


def APPLY():
    return RunRequest("site.yml", "inventory", check=False)


def running(current):
    current.state.safety_put("running", "r1", {"run_id": "r1"})
    return {"receipt": current.receipt}


@pytest.mark.parametrize("key", ["state", "lease"])
def test_the_last_check_waits_for_a_save_and_keeps_its_receipt(held, key):
    current, store = held
    execution, request, looks = running(current), APPLY(), []
    under_way(current, store, key)
    waiting, ended = aside(lambda: current.start(request, execution, refusal=lambda: looks.append(1)))
    waiting.join(.4)
    assert waiting.is_alive()
    store.gate.set()
    waiting.join(3)
    assert ended == [None] and looks == [1]
    assert request.latest_start == execution["receipt"].started + current.remote.START_WINDOW


def test_the_rounds_of_the_last_check_do_not_fail_for_the_same_save(held):
    """Each look at the switches takes long enough for a webhook to come in and to be under way after it."""
    current, store = held
    execution, request, looks = running(current), APPLY(), []
    store.saving = .15

    def look():
        looks.append(aside(lambda: current.state.saw_pusher(1, "james", time.monotonic()))[0])
        time.sleep(.05)
    current.start(request, execution, refusal=look)
    assert request.latest_start and len(looks) == 1


def test_the_last_check_looks_at_the_switches_in_each_round(held):
    current, store = held
    execution, answers = running(current), [None, "applies are disabled on this ferry"]
    execution["receipt"] = Receipt(current.remote, current.remote.epoch, current.remote.clock() - 9, 1)
    with pytest.raises(RunNotStarted, match="applies are disabled"):
        current.start(APPLY(), execution, refusal=lambda: answers.pop(0))
    assert answers == []


@pytest.mark.parametrize("when", ["save under way", "renewal hangs", "receipt too old"])
def test_the_last_check_is_ended_by_a_stop(held, when):
    current, store = held
    current.remote.START_WINDOW = .2 if when == "renewal hangs" else 3  # so it gets to the next round
    execution, stopping, asked = running(current), [], []
    if when == "receipt too old":  # it needs no wait, only another round
        execution["receipt"] = Receipt(current.remote, current.remote.epoch, current.remote.clock() - 9, 1)
        stopping.append("ferry is stopping")
    else:
        under_way(current, store, "lease" if when == "renewal hangs" else "state")
    waiting, ended = aside(lambda: current.start(APPLY(), execution, refusal=lambda: asked.append(1),
                                                 halted=lambda: stopping and stopping[0]))
    if not stopping:
        waiting.join(.6)
        assert waiting.is_alive()
        stopping.append("ferry is stopping")
    waiting.join(1)
    assert [str(error) for error in ended] == ["ferry is stopping; nothing started"] and asked == [1]


def test_the_rounds_of_the_last_check_have_the_same_bound(held):
    current, store = held
    current.remote.START_WINDOW, current.START_WAIT = .1, .3
    execution, looks = running(current), []
    with pytest.raises(RunNotStarted, match="too slow"):
        current.start(APPLY(), execution, refusal=lambda: looks.append(1) or time.sleep(.2))
    assert len(looks) == 2


def test_a_waiting_plan_ends_with_a_stop_but_not_with_the_apply_switch(held, repo, tmp_path):
    current, store = held
    svc = World(repo, tmp_path / "world").svc
    svc.state, svc.locks, svc.standby = current.state, current.locks, False
    current.switch_values = {**current.switch_values, "apply": {"on": False, "reason": "frozen", "time": 0}}
    under_way(current, store, "lease")
    plan, planned = aside(lambda: svc._start_guard(RunRequest("site.yml", "inventory", check=True)))
    waiting, ended = aside(lambda: current.require_ready(halted=lambda: svc.halted("apply")))
    waiting.join(1)
    assert "applies are disabled on this ferry: frozen; nothing started" == str(ended[0])
    assert plan.is_alive()
    store.gate.set()
    plan.join(5)
    assert planned == [None]
    under_way(current, store, "lease")
    plan, planned = aside(lambda: svc._start_guard(RunRequest("site.yml", "inventory", check=True)))
    plan.join(.3)
    assert plan.is_alive()
    svc.stopping.set()
    plan.join(1)
    assert [str(error) for error in planned] == ["ferry is stopping; nothing started"]


def test_the_last_check_mends_a_lost_renewal(held):
    current, store = held
    execution, request = running(current), APPLY()
    current.remote.RENEW, current.remote._renew_at = .5, 0
    execution["receipt"] = Receipt(current.remote, current.remote.epoch, current.remote.clock() - 9, 1)
    real, lost = current.remote.renew, []

    def renew():
        if not lost:
            lost.append(1)
            store.fault = "before"
        return real()
    current.remote.renew = renew
    current.start(request, execution, refusal=lambda: None)
    assert lost and request.latest_start > current.remote.clock()


def test_the_last_check_ends_as_fenced_when_the_lease_goes_meanwhile(held):
    current, store = held
    execution = running(current)
    execution["receipt"] = Receipt(current.remote, current.remote.epoch, current.remote.clock() - 9, 1)
    store.fault, current.remote._renew_at = "before", current.remote.clock() + 99
    waiting, ended = aside(lambda: current.start(APPLY(), execution, refusal=lambda: None))
    waiting.join(.5)
    assert waiting.is_alive()
    current.failure = Fenced()
    waiting.join(1)
    assert len(ended) == 1 and isinstance(ended[0], Fenced)


def test_a_store_too_slow_for_the_window_is_said(held):
    current, store = held
    current.remote.START_WINDOW = .1
    execution = running(current)
    with pytest.raises(RunNotStarted, match="S3 is too slow.*nothing started"):
        current.start(APPLY(), execution, refusal=lambda: time.sleep(.15))


@pytest.mark.parametrize("action", ["check", "apply"])
def test_an_operators_run_waits_too_but_not_after_its_client_hung_up(  # noqa: F811
        repo, tmp_path, monkeypatch, signer, action):
    w = api.__wrapped__(SimpleNamespace(param="webhook"), repo, tmp_path, monkeypatch, signer)
    store = SlowS3()
    current = configure(w, store)
    w.svc.runs = Runs(w.svc, w.svc.runs.verifier)
    w.svc.runs.initialize()
    w.payload["mode"], login = action, w.bao.login
    sign = w.bao.sign_ssh_key

    def signing(*args, **kwargs):
        sign(*args, **kwargs)
        under_way(current, store, "lease")
        return sign.return_value
    try:
        # under way while it signs: the last check waits for it
        w.bao.sign_ssh_key = signing
        waiting, ended = aside(w.request)
        waiting.join(.5)
        assert waiting.is_alive()
        store.gate.set()
        waiting.join(5)
        assert ended[0][0] == 201, ended
        w.svc.locks.release_all(w.svc.locks.get("homelab").holder)
        # and for longer than its client waits: refused in time, and nothing is left behind
        w.bao.sign_ssh_key, w.bao.login = sign, lambda: under_way(current, store, "lease") and "token"
        monkeypatch.setattr("ferry.runs.START_SECONDS", 1.2)
        began = time.monotonic()
        status, answer = w.request()
        assert (status, time.monotonic() - began < 2.5) == (503, True)
        assert "ferry's lease is still being renewed in S3" in answer["error"]
        assert w.svc.locks.get("homelab") is None and sign.call_count == 1
        w.bao.login = login
    finally:
        store.gate.set()
        current.release()
