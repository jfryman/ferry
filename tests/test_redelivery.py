"""A delivery that failed on the way runs when the code host sends it again (#195); one that was handled doesn't.
The state is the real SQLite file, and "again" may be after a restart. Every case runs against both backends."""

import json
import threading

import pytest
from test_gitlab_service import SECRET as GL_SECRET
from test_service import NOW, sign
from test_shared_plans import Side

from ferry.state import SQLiteState

PLANNED = (202, "plan queued")


class Sender(Side):
    def __init__(self, kind, repo, tmp_path):
        super().__init__(kind, repo, tmp_path)
        self.db = tmp_path / "w/state/locks.db"
        self.svc.state = SQLiteState(self.db)
        self.svc.state.saw_head(1, self.w.sha, NOW - 120)

    def restart(self):
        s = self.svc
        self.svc = self.w.svc = type(s)(
            settings=s.settings, vcs=s.vcs, locks=s.locks, workspace=s.workspace, secret=s.secret,
            runner_factory=s.runner_factory, clock=s.clock, state=SQLiteState(self.db))

    def event(self, what):
        """(event name, exact body): an opened change, or a comment on it."""
        if what == "opened":
            name, ev = (("Merge Request Hook", self.w.mr_event()) if self.gitlab
                        else ("pull_request", self.w.pr_event()))
        else:
            name, ev = (("Note Hook", self.w.note_event(what)) if self.gitlab
                        else ("issue_comment", self.w.comment_event(what)))
        return name, json.dumps(ev).encode()

    def send(self, event, key="d1"):
        """One delivery as the code host sees it: (status, text), or None if ferry failed."""
        name, body = event
        try:
            return self.svc.handle(name, key, GL_SECRET.decode() if self.gitlab else sign(body), body)
        except Exception:
            return None

    def failing(self, monkeypatch, *names):
        m = monkeypatch.context()

        class Down:
            def __enter__(_):
                patch = m.__enter__()
                for name in names:
                    patch.setattr(self.svc.vcs, name, self.down)
            __exit__ = staticmethod(m.__exit__)
        return Down()

    @staticmethod
    def down(*a, **kw):
        raise ConnectionError("HTTP 502")


@pytest.fixture(params=["github", "gitlab"])
def side(request, repo, tmp_path):
    return Sender(request.param, repo, tmp_path)


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("what", ["opened", "/ferry plan", "/ferry plan homelab"])
def test_a_failed_access_check_can_be_redelivered(side, monkeypatch, what, restarted):
    event = side.event(what)
    with side.failing(monkeypatch, "can_apply"):
        failed = side.send(event)
    assert (failed[1].startswith("refused") if side.gitlab else failed is None) and side.svc.jobs.empty()
    if restarted:
        side.restart()
    assert side.send(event) == PLANNED
    assert side.send(event) == (200, "duplicate delivery")
    assert side.svc.jobs.qsize() == 1 and side.one()["ok"]


def test_a_failure_after_the_access_check_can_be_redelivered(side, monkeypatch):
    """On GitLab the delivery may have been answered by then: ferry says so on the MR, and a resend works."""
    event = side.event("/ferry plan")
    answers = []
    side.svc._intake.respond = lambda *a: answers.append(a)
    with side.failing(monkeypatch, "get_change_request"):
        failed = side.send(event)
    if side.gitlab:
        assert answers == [(202, "received")] and failed == (202, "intake failed")
        assert "could not confirm" in side.said[-1]["body"]
    else:
        assert failed is None
    side.svc._intake.respond = None
    assert side.send(event) == PLANNED and side.send(event) == (200, "duplicate delivery")


def no_access(side):
    side.svc.vcs.can_apply = lambda user: False


def switched_off(side):
    side.svc._disabled = lambda action: "applies are disabled on this ferry"


def closed(side):
    side.w.closed = True


def head_too_new(side):
    side.svc._head_since = lambda number, sha: None


@pytest.mark.parametrize("what,why", [
    ("/ferry apply", no_access), ("/ferry unlock", no_access), ("/ferry apply", switched_off),
    ("/ferry apply", closed), ("/ferry unlock", closed), ("/ferry apply", head_too_new),
    ("/ferry apply --tags x", None), ("/ferry plan --limit '@/etc/passwd'", None)])
@pytest.mark.parametrize("arrived", [True, False])
def test_a_refusal_is_final_even_if_the_reply_fails(side, monkeypatch, what, why, arrived):
    """The answer to ferry's reply got lost, or the reply itself. What was refused then must not run when the
    same event is sent again after someone got access, or an approval."""
    event, real = side.event(what), side.svc.vcs.post_note

    def lost(*a):
        if arrived:
            real(*a)
        side.down()
    with monkeypatch.context() as m:
        m.setattr(side.svc.vcs, "post_note", lost)
        before = dict(vars(side.svc)), dict(vars(side.svc.vcs))
        if why:
            why(side)
        status, text = side.send(event)
        vars(side.svc).clear(), vars(side.svc).update(before[0])
        vars(side.svc.vcs).clear(), vars(side.svc.vcs).update(before[1])
    side.w.closed = False
    assert status == 202 and "refused" in text and side.svc.jobs.empty()
    assert side.send(event) == (200, "duplicate delivery")
    assert side.send(event, key="d2") == (200, "duplicate delivery") and side.svc.jobs.empty()
    assert len(side.said) == int(arrived)


def test_a_failed_help_reply_can_be_redelivered(side, monkeypatch):
    event = side.event("/ferry help")
    with side.failing(monkeypatch, "post_note"):
        assert side.send(event) is None
    assert side.send(event) == (202, "help posted") and len(side.said) == 1


def test_a_failure_behind_the_queue_is_no_second_job(side, monkeypatch):
    """The job is in: whatever fails after that, sending the event again must not run it twice."""
    event = side.event("/ferry plan")
    with monkeypatch.context() as m:
        m.setattr(side.svc.metrics, "inc", side.down)
        failed = side.send(event)
    assert failed in (None, (202, "intake failed")) and side.svc.jobs.qsize() == 1
    assert side.send(event) == (200, "duplicate delivery")
    assert side.send(event, key="d2") == (200, "duplicate delivery")
    assert side.svc.jobs.qsize() == 1


@pytest.mark.parametrize("what", ["opened", "/ferry plan"])
def test_two_copies_at_the_same_time_run_once(side, monkeypatch, what):
    """Two services' worth of threads on one file, both past the signature when the first is still checking."""
    event, real = side.event(what), side.svc.vcs.can_apply
    inside, go, answers = threading.Event(), threading.Event(), []

    def slow(user):
        inside.set()
        assert go.wait(5)
        return real(user)
    monkeypatch.setattr(side.svc.vcs, "can_apply", slow)
    first = threading.Thread(target=lambda: answers.append(side.send(event, "d1")))
    first.start()
    assert inside.wait(5)
    others = [side.send(event, key) for key in ("d1", "d2")]
    go.set()
    first.join()
    assert others == [(200, "duplicate delivery")] * 2 and answers == [PLANNED]
    assert side.svc.jobs.qsize() == 1


def test_copies_that_race_for_the_file_run_once(side):
    event, start, answers = side.event("/ferry plan"), threading.Barrier(8), []

    def send(key):
        start.wait(5)
        answers.append(side.send(event, key))
    threads = [threading.Thread(target=send, args=(f"d{i % 4}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(answers) == [(200, "duplicate delivery")] * 7 + [PLANNED] and side.svc.jobs.qsize() == 1


def test_a_state_that_cannot_forget_still_reports_the_failure(side, monkeypatch, caplog):
    event = side.event("/ferry plan")
    monkeypatch.setattr(side.svc.state, "forget", side.down)
    with side.failing(monkeypatch, "get_change_request", "post_note"):
        side.send(event)
    assert "couldn't forget a delivery that failed" in caplog.text
