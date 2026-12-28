"""The unlock after a close or merge, and a restart before it ran (#196). The state is the real SQLite file, and
the restart a second service on it. Every case runs against both backends."""

import json
import sqlite3

import pytest
from test_gitlab_service import MR as GL_MR
from test_gitlab_service import SECRET as GL_SECRET
from test_service import NOW, R, sign
from test_shared_plans import Side

from ferry.locks import SQLiteLocks, new_lock
from ferry.service import Job
from ferry.state import MemoryState, SQLiteState


class Closing(Side):
    def __init__(self, kind, repo, tmp_path):
        super().__init__(kind, repo, tmp_path)
        self.db = tmp_path / "w/state/locks.db"
        self.svc.state = SQLiteState(self.db)
        self.svc.state.saw_head(1, self.w.sha, NOW - 120)
        self.say("/ferry plan")
        assert self.one()["ok"] and self.holder == 1

    @property
    def holder(self):
        lock = self.w.locks.get("homelab")
        return lock and lock.holder

    def close(self, action="close"):
        self.w.closed = True
        if self.gitlab:
            name, ev = "Merge Request Hook", self.w.mr_event(action)
        else:
            name, ev = "pull_request", self.w.pr_event("closed")
        self.closing = name, json.dumps(ev).encode()
        return self.redeliver()

    def redeliver(self):
        name, body = self.closing
        return self.svc.handle(name, "c1", GL_SECRET.decode() if self.gitlab else sign(body), body)

    def restart(self):
        s = self.svc
        self.w.locks = SQLiteLocks(self.db)
        self.svc = self.w.svc = type(s)(
            settings=s.settings, vcs=s.vcs, locks=self.w.locks, workspace=s.workspace, secret=s.secret,
            runner_factory=s.runner_factory, clock=s.clock, state=SQLiteState(self.db))
        self.svc.recover_unlocks()  # as serve() does
        self.svc.recover_acks()

    def change_route(self, answer):
        routes = self.w.gl.routes if self.gitlab else self.w.gh.routes
        key = ("GET", GL_MR if self.gitlab else f"{R}/pulls/1")
        old, routes[key] = routes[key], answer
        return lambda: routes.__setitem__(key, old)

    def unlocks(self):
        return [j["result"] for j in self.svc.state.jobs() if j["action"] == "unlock"]


@pytest.fixture(params=["github", "gitlab"])
def side(request, repo, tmp_path):
    return Closing(request.param, repo, tmp_path)


@pytest.mark.parametrize("action", ["close", "merge"])
def test_it_survives_a_restart_and_runs_once(side, action):
    assert side.close(action) == (202, "unlock queued")
    side.restart()
    assert side.redeliver() == (200, "duplicate delivery")
    assert side.svc.active_jobs()[0]["action"] == "unlock"  # so nobody takes this ferry for idle
    side.svc._run_left()
    assert side.holder is None and side.unlocks() == ["ok"] and side.svc.active_jobs() == []
    said = len(side.said)
    side.restart()
    assert side.svc._left == [] and side.unlocks() == ["ok"] and len(side.said) == said


def test_it_survives_a_stop(side):
    """SIGTERM: queued jobs are told off, but nobody comments again on a closed change."""
    side.close()
    side.svc.stopping.set()
    side.svc.tell_waiting()
    side.restart()
    side.svc._run_left()
    assert side.holder is None and side.unlocks() == ["ok"]


def test_without_a_restart_it_is_one_job(side):
    side.close()
    result = side.one()
    assert result["released"] == ["homelab"] and side.unlocks() == ["ok"]
    assert side.svc.state.jobs()[0]["reason"] == "closed"
    side.restart()
    assert side.svc._left == []


def test_a_lock_that_another_change_got_meanwhile_stays(side):
    side.close()
    side.restart()
    assert side.w.locks.release("homelab", 1)  # as a plan of change 2 does with a closed holder
    assert side.w.locks.try_acquire(new_lock("homelab", 2, "b" * 40, "pip")) is None
    side.svc._run_left()
    assert side.holder == 2 and side.unlocks() == ["ok"]


def test_a_change_that_was_reopened_keeps_its_lock(side):
    side.close()
    side.w.closed = False
    side.restart()
    side.svc._run_left()
    assert side.holder == 1 and side.unlocks() == ["ok"] and side.svc._left == []


@pytest.mark.parametrize("answer", [lambda *a: (502, {}), lambda *a: 1 / 0])
def test_a_change_that_cannot_be_read_keeps_its_lock_until_it_can(side, answer):
    """It may have been reopened and planned since: an old close event is no proof."""
    now = [NOW]
    side.svc.clock = lambda: now[0]
    side.close()
    side.restart()
    back = side.change_route(answer)
    side.svc._run_left()
    assert side.holder == 1 and side.unlocks() == []
    back()
    side.svc._run_left()
    assert side.holder == 1  # not every second
    now[0] += 61
    side.svc._run_left()
    assert side.holder is None and side.unlocks() == ["ok"]


def test_a_failed_read_survives_the_next_restart_too(side):
    side.close()
    side.restart()
    back = side.change_route(lambda *a: (502, {}))
    side.svc._run_left()
    side.restart()
    back()
    side.svc._run_left()
    assert side.holder is None and side.unlocks() == ["ok"]


def test_a_deleted_change_holds_nothing(side):
    side.close()
    side.restart()
    side.change_route(lambda *a: (404, {}))
    side.svc._run_left()
    assert side.holder is None and side.unlocks() == ["ok"]


def test_the_worker_runs_it_before_its_queue(side):
    side.close()
    side.restart()
    ran, stop = [], side.svc.stopping
    real = side.svc.run_job

    def run_job(job):
        ran.append(job.action)
        return real(job) if job.action == "unlock" else stop.set()
    side.svc.run_job = run_job
    side.svc.jobs.put(Job("drift"))
    side.svc.worker(stop)
    assert ran == ["unlock", "drift"] and side.holder is None


def test_an_unlock_that_cannot_be_saved_still_runs(side, monkeypatch, caplog):
    def full(job):
        raise sqlite3.OperationalError("database or disk is full")
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "open_job", full)
        assert side.close() == (202, "unlock queued")
    assert "couldn't save the unlock of closed #1" in caplog.text
    assert side.one()["released"] == ["homelab"] and side.unlocks() == ["ok"]


def test_an_unlock_someone_asked_for_is_not_run_later(side):
    """Its change is open, and its ack says that nothing ran."""
    side.say("/ferry unlock")
    side.restart()
    assert side.svc._left == [] and "Nothing ran" in side.said[-1]["body"] and side.holder == 1


@pytest.mark.parametrize("sqlite", [True, False])
def test_a_short_history_keeps_unfinished_jobs(tmp_path, sqlite):
    state = SQLiteState(tmp_path / "s.db", job_history=2) if sqlite else MemoryState(job_history=2)
    waiting = state.open_job({"action": "unlock", "pr": 1, "reason": "closed"})
    for _ in range(5):
        state.record_job({"action": "drift", "result": "ok"})
    assert [r["id"] for r in state.unfinished_jobs()] == [waiting] and len(state.jobs()) == 2
    state.update_job(waiting, {"result": "ok"})
    state.record_job({"action": "drift", "result": "ok"})
    assert [r["id"] for r in state.jobs()] == [7, 6]
