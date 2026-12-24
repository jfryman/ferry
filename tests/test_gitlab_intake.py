"""GitLab's early answer (#137), attacked over real HTTP: a job never exists without a passed access
check, and nobody's request ends without a word."""

import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

import pytest
from test_gitlab_service import SECRET, World
from test_service import clean_run

from ferry.service import BoundedHTTPServer, make_handler


@pytest.fixture
def world(repo, tmp_path):
    w = World(repo, tmp_path / "world", runs=[clean_run() for _ in range(4)])
    w.svc.access_timeout = 0.3
    return w


@contextmanager
def serving(svc, slots=32):
    httpd = BoundedHTTPServer(("127.0.0.1", 0), make_handler(svc), slots)
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


def post(httpd, event, payload, key=None, timeout=5):
    """(status, text) as GitLab sees it; status 0 when the connection was dropped."""
    headers = {"X-Gitlab-Event": event, "X-Gitlab-Token": SECRET.decode()}
    if key:
        headers["Idempotency-Key"] = key
    req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_port}/webhook",
                                 data=json.dumps(payload).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode().strip()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode().strip()
    except OSError:
        return 0, ""


def until(cond, seconds=3):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def stall(monkeypatch, vcs, name, only=lambda *a: True, after=None):
    """Calls to vcs.name wait for the returned event (and then raise `after`, if given)."""
    release, entered, original = threading.Event(), [], getattr(vcs, name)

    def slow(*args, **kw):
        if only(*args):
            entered.append(args)
            assert release.wait(10)
            if after:
                raise after
        return original(*args, **kw)

    monkeypatch.setattr(vcs, name, slow)
    return release, entered


# ---- the access check ---------------------------------------------------------------------------

@pytest.mark.parametrize("command", ["plan", "apply", "unlock"])
@pytest.mark.parametrize("check", ["bot_username", "can_apply"])
def test_a_check_that_answers_late_never_queues(world, monkeypatch, command, check):
    release, entered = stall(monkeypatch, world.svc.vcs, check)
    with serving(world.svc) as httpd:
        status, text = post(httpd, "Note Hook", world.note_event(f"/ferry {command}"))
        assert (status, text) == (202, "refused: access check timed out or unavailable")
        release.set()  # "yes, a Developer", too late
        assert until(lambda: world.svc._checks._value == world.svc.settings.max_connections)  # it has answered
    assert entered and world.svc.jobs.empty()
    assert "Nothing queued" in world.notes[-1]["body"]


@pytest.mark.parametrize("error", [OSError("reset"), ValueError("not json"), KeyError("id")])
def test_a_check_that_fails_never_queues(world, monkeypatch, error):
    def broken(user):
        raise error

    monkeypatch.setattr(world.svc.vcs, "can_apply", broken)
    with serving(world.svc) as httpd:
        assert post(httpd, "Note Hook", world.note_event("/ferry apply"))[1].startswith("refused")
    assert world.svc.jobs.empty() and "Nothing queued" in world.notes[-1]["body"]


def test_the_deadline_is_for_all_checks_together(world, monkeypatch):
    slow = world.svc.vcs.can_apply

    def each_nearly_there(user):
        time.sleep(0.2)
        return slow(user)

    world.developers.add("mallory")
    monkeypatch.setattr(world.svc.vcs, "can_apply", each_nearly_there)
    with serving(world.svc) as httpd:  # author, then pusher: 0.4 s of 0.3
        text = post(httpd, "Merge Request Hook", world.mr_event("update", oldrev="a" * 40, user="mallory"))[1]
    assert text.startswith("refused") and world.svc.jobs.empty()


# ---- the same delivery twice --------------------------------------------------------------------

def test_the_same_delivery_twice_is_one_job(world, monkeypatch):
    release, entered = stall(monkeypatch, world.svc.vcs, "get_change_request")
    ev = world.note_event("/ferry plan")
    with serving(world.svc) as httpd:
        assert post(httpd, "Note Hook", ev, "k1") == (202, "received")
        assert until(lambda: entered)
        assert post(httpd, "Note Hook", ev, "k1") == (200, "duplicate delivery")  # while the first is at it
        assert post(httpd, "Note Hook", {**ev, "x": 1}, "k2") == (200, "duplicate comment")
        release.set()
        assert until(lambda: world.svc.jobs.qsize() == 1)
        assert post(httpd, "Note Hook", ev, "k1") == (200, "duplicate delivery")
    assert world.svc.jobs.qsize() == 1


# ---- a push, where nobody commented -------------------------------------------------------------

def test_a_push_whose_check_timed_out_says_which_plan_is_missing(world, monkeypatch):
    release, _ = stall(monkeypatch, world.svc.vcs, "plan_identity")
    with serving(world.svc) as httpd:
        assert post(httpd, "Merge Request Hook", world.mr_event("update", oldrev="a" * 40))[0] == 202
        release.set()
    body = world.notes[-1]["body"]
    assert "automatic plan" in body and "`/ferry plan`" in body and world.sha[:12] in body
    assert "comment again" not in body  # nobody commented


def test_a_refusal_nobody_could_be_told_about_is_counted(world, monkeypatch):
    def down(*a, **k):
        raise OSError("GitLab is down")

    for name in ("plan_identity", "post_note"):
        monkeypatch.setattr(world.svc.vcs, name, down)
    with serving(world.svc) as httpd:
        assert post(httpd, "Merge Request Hook", world.mr_event())[0] == 202
        assert until(lambda: 'ferry_webhook_rejected_total{reason="access_unavailable"} 1'
                     in world.svc.render_metrics()), world.svc.render_metrics()


# ---- slots --------------------------------------------------------------------------------------

def test_slow_calls_after_the_answer_fill_the_slots_and_give_them_back(world, monkeypatch):
    """What an operator sees with every slot taken: the next webhook's connection is dropped (GitLab logs
    a failed delivery), none of the accepted ones is lost, and intake recovers by itself."""
    world.svc.settings.max_connections = 3
    release, entered = stall(monkeypatch, world.svc.vcs, "get_change_request")
    with serving(world.svc, slots=3) as httpd:
        for _ in range(3):
            assert post(httpd, "Note Hook", world.note_event("/ferry apply")) == (202, "received")
        assert until(lambda: len(entered) == 3)
        assert post(httpd, "Note Hook", world.note_event("/ferry apply"))[0] == 0
        release.set()
        assert until(lambda: world.svc.jobs.qsize() == 3)
        assert until(lambda: post(httpd, "Note Hook", world.note_event("/ferry apply")) == (202, "received"))
        assert until(lambda: world.svc.jobs.qsize() == 4)


def test_stalled_checks_never_outnumber_the_slots_and_refuse_out_loud(world, monkeypatch):
    world.svc.settings.max_connections = 2
    world.svc.__post_init__()
    release, entered = stall(monkeypatch, world.svc.vcs, "can_apply")
    with serving(world.svc, slots=2) as httpd:
        for _ in range(4):
            assert until(lambda: post(httpd, "Note Hook", world.note_event("/ferry plan"))[1].startswith("refused"))
        assert len(entered) == 2  # the later ones didn't start a third lookup
        release.set()
    assert world.svc.jobs.empty() and sum("Nothing queued" in n["body"] for n in world.notes) >= 4


# ---- a restart ----------------------------------------------------------------------------------

def test_a_kill_between_the_answer_and_the_ack_loses_that_request_only(world, monkeypatch):
    """The documented limit: a receipt isn't durable. Nothing runs, nothing is said; a new comment works."""
    with monkeypatch.context() as m:
        release, entered = stall(m, world.svc.vcs, "get_change_request", after=ConnectionAbortedError("killed"))
        m.setattr(world.svc.vcs, "post_note", lambda *a: 1 / 0)  # a dead process says nothing
        with serving(world.svc) as httpd:
            assert post(httpd, "Note Hook", world.note_event("/ferry apply")) == (202, "received")
            assert until(lambda: entered)
            release.set()
            assert until(lambda: 'reason="intake_failed"} 1' in world.svc.render_metrics())
    world.svc.__post_init__()  # a new process on the same state
    world.svc.recover_acks()
    assert world.svc.jobs.empty() and not world.notes
    assert world.deliver("Note Hook", world.note_event("/ferry plan")) == (202, "plan queued")


def test_a_stop_between_the_answer_and_the_queue_is_said(world, monkeypatch):
    release, entered = stall(monkeypatch, world.svc.vcs, "get_change_request")
    with serving(world.svc) as httpd:
        assert post(httpd, "Note Hook", world.note_event("/ferry plan")) == (202, "received")
        assert until(lambda: entered)
        world.svc.stopping.set()  # SIGTERM
        release.set()
        assert until(lambda: world.notes and "ferry is stopping" in world.notes[-1]["body"])
    assert world.svc.jobs.empty()


def test_standby_refuses_before_gitlab_receipt(world):
    world.svc.standby = True
    with serving(world.svc) as httpd:
        assert post(httpd, "Note Hook", world.note_event("/ferry plan"))[0] == 503
    assert world.svc.jobs.empty() and not world.notes
    assert 'reason="standby"} 1' in world.svc.render_metrics()
