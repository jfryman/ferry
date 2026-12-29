"""A kill of `ferry serve` and what the next one says about it (#194). The state is the real SQLite file, the
"next one" a second service on it, and the kill a BaseException at the point in question: nothing after it runs
except `finally`. Every case runs against both backends."""

import json
import sqlite3
from contextlib import closing

import pytest
from fakes import CommitStatuses, ev_stats, stats
from test_catchup import applied, plan_with_deferred
from test_gitlab_service import BOT as GL_BOT, P as GL_P
from test_service import BOT, NOW, R, clean_run, count_credentials, failed_run
from test_shared_plans import Side

from ferry import render
from ferry.audit import AuditSink, AuditStore
from ferry.engine import Engine, Outcome
from ferry.locks import SQLiteLocks
from ferry.results import HostResult, RunResult
from ferry.service import AUTO_PASS, Job
from ferry.state import MemoryState, SQLiteState


# What the status of a run that a restart cut off becomes (#202), by code host (GitLab: True).
CUT = {gitlab: {"plan": (failed, "ferry restarted while this ran"),
                "apply": (failed, "ferry restarted while this ran: it may have stopped part-way")}
       for gitlab, failed in ((False, "error"), (True, "failed"))}
UNSAVED_STATUS = "applied, but not all of it was saved: see the comment"


class Killed(BaseException):
    pass


class Restartable(Side):
    def __init__(self, kind, repo, tmp_path, **kw):
        super().__init__(kind, repo, tmp_path, **kw)
        self.db = tmp_path / "w/state/locks.db"
        self.svc.state = SQLiteState(self.db)
        self.svc.state.saw_head(1, self.w.sha, NOW - 120)
        self.posted = []
        self.host = CommitStatuses(self.gitlab, GL_BOT if self.gitlab else BOT, self.posted)
        self.host.route(self.w.gl.routes if self.gitlab else self.w.gh.routes, GL_P if self.gitlab else R, self.w.sha)
        self.svc.settings.commit_status = True

    def approve(self):
        if self.gitlab:  # after the head arrived, or GitLab's approval can't count
            self.w.approved_by.append({"user": {"username": "alice"}, "approved_at": "2026-12-01T00:00:00Z"})
        else:
            super().approve()

    def restart(self, recover=True):
        """A new service on the same files, and the same code host."""
        s = self.svc
        self.w.locks = SQLiteLocks(self.db)
        self.svc = self.w.svc = type(s)(
            settings=s.settings, vcs=s.vcs, locks=self.w.locks, workspace=s.workspace, secret=s.secret,
            runner_factory=s.runner_factory, clock=s.clock, state=SQLiteState(self.db))
        self.svc.audit = s.audit
        if recover:
            self.svc.recover_acks()

    def killed_before_the_row_closes(self, monkeypatch):
        """Run the next job; ferry dies when it would save the job's result."""
        real = self.svc.state.update_job

        def update(job_id, fields):
            if fields.get("result") not in (None, "running"):
                raise Killed
            real(job_id, fields)
        with monkeypatch.context() as m:
            m.setattr(self.svc.state, "update_job", update)
            with pytest.raises(Killed):
                self.one()

    def killed_at(self, monkeypatch, where, name):
        """Run the next job; ferry dies when it calls `where.name`."""
        def die(*a, **kw):
            raise Killed
        with monkeypatch.context() as m:
            m.setattr(where, name, die)
            with pytest.raises(Killed):
                self.one()

    def planned(self, command="/ferry plan"):
        self.say(command)
        assert self.one()["ok"]
        self.approve()

    def marker(self, i=-1):
        return render.trusted_marker(self.said[i]["body"], self.svc.marker_key())

    def bodies(self):
        return [c["body"] for c in self.said]

    def statuses(self, name):
        key = "name" if self.gitlab else "context"
        return [(p["state"], p["description"]) for p in self.posted if p[key] == name]

    @property
    def rows(self):
        """Every job's result, oldest first; an unfinished one shows as queued or running."""
        return [r["result"] for r in sorted(self.svc.state.jobs() + self.svc.state.unfinished_jobs(),
                                            key=lambda r: r["id"])]


@pytest.fixture(params=["github", "gitlab"])
def kind(request):
    return request.param


@pytest.fixture
def side(kind, repo, tmp_path):
    return Restartable(kind, repo, tmp_path)


@pytest.fixture
def two(kind, repo, tmp_path):
    return Restartable(kind, repo, tmp_path, two=True)


# ---- the result was out --------------------------------------------------------------------------

def test_a_posted_plan_stays_and_can_be_applied(side, monkeypatch):
    side.say("/ferry plan")
    side.killed_before_the_row_closes(monkeypatch)
    before = side.bodies()
    side.restart()
    assert side.bodies() == before and side.marker()[0] == "plan"
    assert side.rows == ["ok"]
    side.approve()
    side.say("/ferry apply")
    assert side.one()["ok"]


@pytest.mark.parametrize("command", ["/ferry apply", "/ferry apply homelab"])
def test_a_posted_apply_stays(side, monkeypatch, command):
    side.planned()
    side.say(command)
    side.killed_before_the_row_closes(monkeypatch)
    before = side.bodies()
    side.restart()
    assert side.bodies() == before and side.marker()[1]["ok"] is True
    assert side.rows == ["ok", "ok"]


def test_a_posted_failure_stays_a_failure(kind, repo, tmp_path, monkeypatch):
    side = Restartable(kind, repo, tmp_path, runs=[clean_run(), failed_run()])
    side.planned()
    side.say("/ferry apply")
    side.killed_at(monkeypatch, side.svc, "_apply_status")
    side.restart()
    assert "apply had failures" in side.bodies()[-1] and side.rows == ["ok", "failed"]
    assert side.statuses("ferry/apply: homelab")[-1] == (
        "failed" if side.gitlab else "failure", "apply had failures")


def test_the_status_is_set_after_the_restart(side, monkeypatch):
    side.say("/ferry plan")
    side.killed_at(monkeypatch, side.svc, "_plan_status")
    assert not side.statuses("ferry/apply: homelab")
    side.restart()
    assert side.statuses("ferry/plan: homelab")[-1] == ("success", "plan is clean")
    assert side.statuses("ferry/apply: homelab") == [("pending", "planned; not applied yet")]
    side.approve()
    side.say("/ferry apply")
    side.killed_at(monkeypatch, side.svc, "_apply_status")
    side.restart()
    assert side.statuses("ferry/apply: homelab")[-1] == ("success", f"applied by {side.first}")


@pytest.mark.parametrize("readable", [True, False])
def test_an_unchanged_plan_passes_its_apply_status_after_the_restart(kind, repo, tmp_path, monkeypatch, readable):
    """apply.auto_pass_unchanged, as at a normal end; without ferry.yaml it isn't passed."""
    (repo / "ferry.yaml").write_text((repo / "ferry.yaml").read_text() + "  auto_pass_unchanged: true\n")
    side = Restartable(kind, repo, tmp_path, runs=[([ev_stats(**{"ntp-1": stats(ok=5)})], 0)])
    side.say("/ferry plan")
    side.killed_at(monkeypatch, side.svc, "_plan_status")
    if not readable:
        monkeypatch.setattr(side.svc.workspace, "main", lambda branch: 1 / 0)
    side.restart()
    assert side.rows == ["ok"] and side.statuses("ferry/apply: homelab")[-1] == (
        ("success", AUTO_PASS) if readable else ("pending", "planned; not applied yet"))


def test_a_result_in_a_new_comment_is_found(side, monkeypatch):
    """The ack can't be edited, so the result went below it. The ack then says where it is."""
    side.say("/ferry plan")
    with monkeypatch.context() as m:
        m.setattr(side.svc, "_edit_ack", lambda *a: False)
        side.killed_before_the_row_closes(m)
    assert render.ack_state(side.bodies()[0]) == "queued" and side.marker()[0] == "plan"
    side.restart()
    assert "The result is in the comment below" in side.bodies()[0] and len(side.said) == 2
    assert side.rows == ["ok"]


def test_a_posted_unlock_stays_and_the_plan_before_it_is_void(side, monkeypatch):
    side.planned()
    side.say("/ferry unlock")
    side.killed_before_the_row_closes(monkeypatch)
    side.restart()
    assert side.marker()[0] == "unlock" and side.rows == ["ok", "ok"]
    side.say("/ferry apply")
    assert any("/ferry unlock" in r for r in side.one()["inventories"]["homelab"]["reasons"])


def test_a_posted_refusal_stays(side, monkeypatch):
    side.say("/ferry plan")
    side.one()
    side.say("/ferry apply")  # not approved
    side.killed_before_the_row_closes(monkeypatch)
    side.restart()
    assert "refused" in side.bodies()[1] and "restarted before it closed this job" in side.bodies()[2]
    side.restart()
    assert len(side.said) == 3 and side.rows == ["ok", "error"]


# ---- "running" couldn't be saved (#197) -----------------------------------------------------------

def disk_full(*a):
    raise sqlite3.OperationalError("database or disk is full")


@pytest.fixture
def minted(monkeypatch):
    return count_credentials(monkeypatch)


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_nothing_starts_that_a_restart_would_deny(side, monkeypatch, minted, action):
    if action == "apply":
        side.planned()
    else:
        side.svc._inventories = ("homelab",)  # an earlier job read ferry.yaml
    runs, creds, held = len(side.runner.requests), len(minted), side.w.locks.get("homelab")
    side.say(f"/ferry {action}")
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "update_job", disk_full)
        result = side.one()
    assert (result["result"], result["error"]) == ("error", "ferry couldn't write its state file")
    assert len(side.runner.requests) == runs and len(minted) == creds
    said = side.bodies()[-1]
    assert "not run" in said and "Nothing ran against the hosts" in said and f"`/ferry {action}` again" in said
    assert side.statuses(f"ferry/{action}: homelab")[-1][1] == "not run: ferry couldn't save its state"
    assert side.w.locks.get("homelab") == held and side.svc._pending == {}
    assert side.rows[-1] == "queued"  # that is still what the file says ...
    before = side.bodies()
    side.restart()
    assert side.bodies() == before and side.rows[-1] == "error"  # ... and a restart agrees with the comment
    side.say(f"/ferry {action}")
    assert side.one()["ok"] and side.rows[-1] == "ok"


def test_the_next_apply_works_without_a_restart(side, monkeypatch):
    side.planned()
    side.say("/ferry apply")
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "update_job", disk_full)
        side.one()
    side.say("/ferry apply")
    assert side.one()["ok"] and [r.check for r in side.runner.requests] == [True, False]


def test_a_refused_start_that_cannot_be_told_is_in_the_log(side, monkeypatch, caplog):
    side.planned()
    side.say("/ferry apply")
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "update_job", disk_full)
        for name in ("edit_note", "post_note"):
            m.setattr(side.svc.vcs, name, lambda *a: 1 / 0)
        side.one()
    assert "job 2 (apply for #1) not started: ferry couldn't write its state file" in caplog.text
    assert "disk is full" in caplog.text and "couldn't report on #1" in caplog.text
    assert len(side.runner.requests) == 1


def test_an_apply_whose_row_could_not_be_opened_gets_one_before_it_runs(side, monkeypatch):
    side.planned()
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "open_job", disk_full)
        side.say("/ferry apply")
    side.killed_at(monkeypatch, side.runner, "run")
    side.restart()
    assert "may have stopped part-way" in side.bodies()[-1] and side.rows == ["ok", "error"]


def test_an_apply_without_a_row_does_not_start(side, monkeypatch):
    side.planned()
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "open_job", disk_full)
        side.say("/ferry apply")
        assert side.one()["result"] == "error"
    assert len(side.runner.requests) == 1 and "Nothing ran against the hosts" in side.bodies()[-1]


def test_a_real_unwritable_file(side):
    """Not a stand-in: another program holds the write lock, and SQLite gives up waiting."""
    side.planned()
    side.say("/ferry apply")
    real = side.svc.state._connect
    side.svc.state._connect = lambda: sqlite3.connect(side.db, timeout=0, isolation_level=None)
    with closing(sqlite3.connect(side.db, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert side.one()["result"] == "error"
    side.svc.state._connect = real
    assert len(side.runner.requests) == 1 and "Nothing ran against the hosts" in side.bodies()[-1]
    side.say("/ferry apply")
    assert side.one()["ok"]


def test_the_worker_outlives_a_failed_clean_up(side, monkeypatch):
    """Found in the lab: on an unwritable file, giving back a stale drift lock raised, and no job ran after it."""
    side.planned()
    side.say("/ferry apply")
    with monkeypatch.context() as m:
        m.setattr(side.svc, "recover_drift", disk_full)
        m.setattr(side.svc.state, "update_job", disk_full)
        assert side.one()["result"] == "error"
    assert "Nothing ran against the hosts" in side.bodies()[-1]


def test_an_unlock_runs_all_the_same(side, monkeypatch):
    side.planned()
    side.say("/ferry unlock")
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "update_job", disk_full)
        assert side.one()["released"] == ["homelab"]
    before = side.bodies()
    side.restart()
    assert side.bodies() == before and side.rows == ["ok", "ok"]  # its result was posted, whatever the row says


# ---- several inventories -------------------------------------------------------------------------

@pytest.mark.parametrize("action", ["plan", "apply"])
def test_only_some_results_were_posted(two, monkeypatch, action):
    if action == "apply":
        two.planned()
    two.say(f"/ferry {action}")
    start, run, n = len(two.said) - 1, two.runner.run, []

    def second_dies(req):
        n.append(req)
        if len(n) == 2:
            raise Killed
        return run(req)
    with monkeypatch.context() as m:
        m.setattr(two.runner, "run", second_dies)
        with pytest.raises(Killed):
            two.one()
    result = two.bodies()[start]
    two.restart()
    after = two.bodies()[start:]
    assert after[0] == result and len(after) == 2
    assert "stand: `homelab`" in after[1] and "may have stopped part-way" in after[1] and "`prod`" not in after[1]
    assert two.rows[-1] == "error"
    assert two.statuses(f"ferry/{action}: homelab")[-1][0] == "success"


def test_all_results_were_posted(two, monkeypatch):
    two.planned()
    two.say("/ferry apply")
    two.killed_before_the_row_closes(monkeypatch)
    before = two.bodies()
    two.restart()
    assert two.bodies() == before and two.rows == ["ok", "ok"]


def test_an_apply_whose_second_inventory_was_refused_ends_as_refused(two, monkeypatch):
    two.planned("/ferry plan homelab")
    two.say("/ferry apply")  # prod has no plan: refused before homelab is applied
    two.killed_before_the_row_closes(monkeypatch)
    before = two.bodies()
    assert "`prod`" in before[1] and "refused" in before[1] and "`homelab`" in before[2] and "applied" in before[2]
    two.restart()
    assert two.bodies() == before and two.rows == ["ok", "refused"]


def test_with_live_pages_the_second_inventorys_own_comment_says_it_stopped(two, tmp_path, monkeypatch):
    two.svc.settings.audit_db, two.svc.settings.audit_url = str(tmp_path / "audit.db"), "https://ferry.example/audit"
    two.svc.setup_audit()
    two.say("/ferry plan")
    run, n = two.runner.run, []

    def second_dies(req):
        n.append(req)
        if len(n) == 2:
            raise Killed
        return run(req)
    with monkeypatch.context() as m:
        m.setattr(two.runner, "run", second_dies)
        with pytest.raises(Killed):
            two.one()
    first, second = two.bodies()
    assert render.ack_state(second) == "running"
    two.restart()
    assert two.bodies()[0] == first and len(two.said) == 2
    assert "stopped" in two.bodies()[1] and "stand: `homelab`" in two.bodies()[1]


def test_an_apply_that_stopped_at_its_first_inventory_still_says_so(kind, repo, tmp_path, monkeypatch):
    two = Restartable(kind, repo, tmp_path, two=True, runs=[clean_run(), clean_run(), failed_run()])
    two.planned()
    two.say("/ferry apply")
    two.killed_at(monkeypatch, two.svc, "_not_run_body")
    n = len(two.said)
    two.restart()
    assert two.rows == ["ok", "failed"] and len(two.said) == n + 1
    assert "`prod` not run" in two.bodies()[-1] and "`homelab` didn't apply cleanly" in two.bodies()[-1]
    assert two.statuses("ferry/apply: prod")[-1][1] == "not run: `homelab` didn't apply cleanly"


def test_the_not_run_comment_is_not_repeated(kind, repo, tmp_path, monkeypatch):
    two = Restartable(kind, repo, tmp_path, two=True, runs=[clean_run(), clean_run(), failed_run()])
    two.planned()
    two.say("/ferry apply")
    two.killed_before_the_row_closes(monkeypatch)
    before = two.bodies()
    two.restart()
    assert two.bodies() == before and two.rows == ["ok", "failed"]


# ---- what doesn't count --------------------------------------------------------------------------

def forged(side, m):
    return render.marker("apply", {**m, "job": 2}, b"not ferry's key")


def older_run(side, m):
    return render.marker("apply", m, side.svc.marker_key())  # as signed for job 2


def other_inventory(side, m):
    return render.marker("apply", {**m, "job": 3, "inventory": "prod"}, side.svc.marker_key())


def other_commit(side, m):
    return render.marker("apply", {**m, "job": 3, "sha": "a" * 40}, side.svc.marker_key())


def before_the_job(side, m):
    """The state file was lost, and the numbers started again."""
    return render.marker("apply", {**m, "job": 3, "at": NOW - 1}, side.svc.marker_key())


@pytest.mark.parametrize("line", [forged, older_run, other_inventory, other_commit, before_the_job])
def test_a_marker_that_is_not_the_jobs_own_does_not_count(side, monkeypatch, line):
    side.runner.queue += [clean_run(), clean_run()]
    side.planned()
    side.say("/ferry apply")  # job 2, on the same head: done
    assert side.one()["ok"]
    m = {k: v for k, v in side.marker()[1].items() if k != "mac"}
    side.say("/ferry apply homelab")  # job 3 dies in its run
    side.killed_at(monkeypatch, side.runner, "run")
    side.said[-1]["body"] = "### ferry apply: `homelab` ✅ applied\n\n" + line(side, m)
    n = len(side.posted)
    side.restart()
    assert side.rows == ["ok", "ok", "error"]
    [end] = side.posted[n:]  # nothing but the end of job 3's own status (#202)
    assert (end["state"], end["description"]) == CUT[side.gitlab]["apply"]
    assert "may have stopped part-way" in side.bodies()[-1] and len(side.said) == 4


def test_a_marker_in_someone_elses_comment_does_not_count(side, monkeypatch):
    side.planned()
    side.say("/ferry apply")
    side.killed_at(monkeypatch, side.runner, "run")
    m = {"v": 1, "inventory": "homelab", "sha": side.w.sha, "ok": True, "at": NOW, "job": 2, "end": "ok"}
    who = {"author": {"username": "alice"}} if side.gitlab else {"user": {"login": "james"}}
    side.said.append({"id": 99, **who, "created_at": "t",
                      "body": render.marker("apply", m, side.svc.marker_key())})
    side.restart()
    assert "may have stopped part-way" in side.bodies()[1] and side.rows == ["ok", "error"]


# ---- the change can't be read --------------------------------------------------------------------

def test_unreadable_comments_change_nothing_until_they_can_be_read(side, monkeypatch, caplog):
    side.say("/ferry plan")
    side.killed_before_the_row_closes(monkeypatch)
    before, now = side.bodies(), [NOW]
    side.svc.clock = lambda: now[0]

    def down(*a):
        raise ConnectionError("down")
    with monkeypatch.context() as m:
        m.setattr(side.svc.vcs, "list_notes", down)
        side.restart()
        assert side.bodies() == before and side.rows == ["running"]
        assert "can't be read: nothing changed" in caplog.text
    stop = side.svc.stopping
    monkeypatch.setattr(side.svc.jobs, "get", lambda timeout: stop.set() or None)  # one turn of the worker
    side.svc.worker(stop)
    assert side.rows == ["running"]  # not every second
    now[0] += 61
    stop.clear()
    side.svc.worker(stop)
    assert side.bodies() == before and side.rows == ["ok"]


def test_a_status_that_something_newer_replaced_is_left_alone(side, monkeypatch):
    side.say("/ferry plan")
    side.killed_at(monkeypatch, side.svc, "_plan_status")
    with monkeypatch.context() as m:
        m.setattr(side.svc.vcs, "list_notes", lambda *a: 1 / 0)
        side.restart()
    side.svc.clock = lambda: NOW + 30
    side.runner.queue.insert(0, failed_run())
    side.say("/ferry plan")
    assert not side.one()["ok"]
    side.svc.recover_acks(only=side.svc._unread)
    assert side.rows == ["ok", "failed"]
    assert side.statuses("ferry/plan: homelab")[-1][1] == "plan is not clean"


def test_a_state_that_stays_unwritable_does_not_fill_the_change(side, monkeypatch):
    side.planned()
    side.say("/ferry apply")  # refused below: its result has no marker
    monkeypatch.setattr(side.svc, "_disabled", lambda action: "off")
    side.killed_before_the_row_closes(monkeypatch)
    side.restart(recover=False)
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "update_job", lambda *a: 1 / 0)
        for _ in range(3):
            side.svc.recover_acks()
    assert len(side.said) == 3 and side.svc._unread == {2}
    side.svc.recover_acks()
    assert len(side.said) == 3 and side.rows == ["ok", "error"]


# ---- what an apply leaves for later --------------------------------------------------------------

@pytest.fixture
def deferring(kind, repo, tmp_path):
    side = Restartable(kind, repo, tmp_path, runs=[plan_with_deferred(), applied("ntp-1")])
    side.svc.audit = AuditSink(AuditStore(tmp_path / "audit.db", key=b"k"), "https://ferry.example/audit",
                               "acme/ansible")
    side.planned()
    side.say("/ferry apply")
    return side


@pytest.mark.parametrize("posted", [True, False])
def test_deferred_hosts_and_the_applied_commit_are_kept(deferring, monkeypatch, posted):
    side = deferring
    if posted:
        side.killed_at(monkeypatch, side.svc, "_apply_status")
    else:
        side.killed_at(monkeypatch, side.svc, "_post_result")
    side.restart()
    [row] = side.svc.state.defer_rows("homelab")
    assert (row["host"], row["state"], row["pr"]) == ("printer-1", "merge", 1) and row["run_id"]
    [kept] = side.svc.state.applied_get("homelab")["history"]
    assert kept["sha"] == side.w.sha and kept["tree"]
    assert side.rows[-1] == ("ok" if posted else "error")


def test_an_apply_of_0_18_2_says_which_deferred_hosts_it_lost(deferring, monkeypatch):
    side = deferring
    monkeypatch.setattr(Engine, "_stamp", lambda *a: None)  # its markers name no job ...
    monkeypatch.setattr(side.svc, "_track_deferred", lambda *a: None)  # ... and it tracked after posting
    side.killed_before_the_row_closes(monkeypatch)
    before = side.bodies()
    side.restart()
    assert side.bodies()[:2] == before and side.rows == ["ok", "ok"]
    assert "printer" in side.bodies()[2] and "won't be caught up" in side.bodies()[2]


# ---- results of 0.18.2, whose markers name no job ------------------------------------------------

def test_an_old_result_counts_on_the_jobs_own_comment(side, monkeypatch):
    monkeypatch.setattr(Engine, "_stamp", lambda *a: None)
    side.say("/ferry plan")
    side.killed_before_the_row_closes(monkeypatch)
    before = side.bodies()
    side.restart()
    assert side.bodies() == before and "job" not in side.marker()[1] and side.rows == ["ok"]


def test_an_old_result_of_one_of_two_inventories_is_kept(two, monkeypatch):
    monkeypatch.setattr(Engine, "_stamp", lambda *a: None)
    two.say("/ferry plan")
    two.killed_before_the_row_closes(monkeypatch)
    before = two.bodies()
    two.restart()
    assert two.bodies()[:2] == before and "stand: `homelab`" in two.bodies()[2] and two.rows == ["error"]


def test_the_markers_job_is_signed(side):
    side.say("/ferry plan")
    side.one()
    m = side.marker()[1]
    assert (m["job"], m["end"]) == (1, "ok")
    line = side.bodies()[0].splitlines()[-1]
    assert render.trusted_marker(line.replace('"job": 1', '"job": 2'), side.svc.marker_key()) is None
    assert json.loads(line[len("<!-- ferry:plan "):-len(" -->")])["job"] == 1


# ---- what an apply leaves for later couldn't be saved ---------------------------------------------

def apply_status(side, inv="homelab"):
    return side.statuses(f"ferry/apply: {inv}")[-1]


def failed_status(side):
    return "failed" if side.gitlab else "failure"


@pytest.mark.parametrize("name", ["applied_put", "defer_put", "defer_rows"])
def test_a_host_that_could_not_be_saved_is_named(deferring, monkeypatch, name):
    side = deferring
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, name, disk_full)
        assert side.one()["result"] == "error"
    said = side.bodies()[-1]
    assert "applied" in said.splitlines()[0] and "✅" not in said.splitlines()[0]
    assert "`printer-1`" in said.split("Not saved")[1].splitlines()[0] and "`/ferry apply homelab` again" in said
    assert side.marker()[1]["ok"] is True and side.marker()[1]["unsaved"] == ["printer-1"]
    assert apply_status(side) == (failed_status(side), UNSAVED_STATUS) and side.rows == ["ok", "error"]
    before = side.bodies()
    side.restart()
    assert side.bodies() == before and side.rows == ["ok", "error"] and apply_status(side)[0] == failed_status(side)
    # What the comment asks for: once the file can be written, the same apply saves it.
    side.runner.queue.insert(0, applied("ntp-1"))
    side.say("/ferry apply homelab")
    assert side.one()["ok"] and apply_status(side)[0] == "success"
    [row] = side.svc.state.defer_rows("homelab")
    assert row["host"] == "printer-1" and side.svc.state.applied_get("homelab")["history"]


@pytest.mark.parametrize("where", ["row", "status"])
def test_a_restart_tells_the_same_of_an_apply_that_was_not_saved(deferring, monkeypatch, where):
    side = deferring
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "defer_put", disk_full)
        if where == "row":
            side.killed_before_the_row_closes(m)
        else:
            side.killed_at(m, side.svc, "_apply_status")
    before = side.bodies()
    side.restart()
    assert side.bodies() == before and "`printer-1`" in before[-1] and side.rows == ["ok", "error"]
    assert apply_status(side) == (failed_status(side), UNSAVED_STATUS)


def test_hosts_of_other_changes_that_catch_up_would_now_skip_are_named_too(side, monkeypatch):
    """Without the applied commit, catch-up takes the default branch for something ferry never applied."""
    waiting = {"inventory": "homelab", "host": "printer-7", "pr": 5, "sha": "b" * 40, "state": "merge", "since": NOW}
    side.svc.state.defer_put(waiting)
    side.planned()
    side.say("/ferry apply")
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "applied_put", disk_full)
        side.one()
    assert side.marker()[1]["unsaved"] == ["printer-7"] and "`printer-7`" in side.bodies()[-1]
    assert side.svc.state.defer_rows("homelab") == [waiting]


def test_a_covered_host_that_could_not_be_dropped_is_not_called_covered(side, monkeypatch):
    side.svc.state.defer_put({"inventory": "homelab", "host": "ntp-1", "pr": 5, "sha": "b" * 40, "state": "merge",
                              "since": NOW})
    side.planned()
    side.say("/ferry apply")
    noted = []
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "defer_drop", disk_full)
        m.setattr(side.svc, "_followup", lambda *a, **kw: noted.append(a))
        assert side.one()["result"] == "error"
    assert not noted and side.marker()[1]["unsaved"] == []  # ntp-1 misses nothing: it was applied just now
    assert "Not saved" in side.bodies()[-1] and "not catch up" not in side.bodies()[-1]


@pytest.mark.parametrize("ok,fails,left", [
    (False, "defer_put", ["skip-2"]), (False, "defer_drop", []),
    (True, "defer_put", ["far", "skip-1", "skip-2"]), (True, "defer_drop", ["far", "skip-1", "skip-2"]),
    (True, "applied_put", ["far", "skip-1", "skip-2"]), (True, None, None), (False, None, None)])
def test_the_hosts_named_are_those_catch_up_can_miss(side, monkeypatch, ok, fails, left):
    """After a failed apply each host stands for itself. A clean one is saved as a whole: catch-up runs only from
    a commit that is known as applied, and that is written last."""
    st = side.svc.state
    for host in ("done-1", "done-2", "far"):
        st.defer_put({"inventory": "homelab", "host": host, "pr": 5})
    run = RunResult(0 if ok else 2, hosts={h: HostResult(h, changed=1) for h in ("done-1", "done-2")})
    out = Outcome(ok, "apply", run=run, extra={"skipped_deferred": ["skip-1", "skip-2"]})
    if fails:
        real, n = getattr(st, fails), []

        def second_time(*a):
            n.append(a)
            if len(n) == 2 or fails == "applied_put":
                disk_full()
            real(*a)
        monkeypatch.setattr(st, fails, second_time)
    got = side.svc._track_deferred(Job("apply", 1, side.w.sha), "homelab", out, {}, side.repo)
    assert got == left
    if not fails:
        assert [r["host"] for r in st.defer_rows()] == ["far", "skip-1", "skip-2"]
        assert bool(st.applied_get("homelab")) == ok


def test_an_apply_that_failed_and_was_not_saved_says_both(kind, repo, tmp_path, monkeypatch):
    side = Restartable(kind, repo, tmp_path, runs=[plan_with_deferred(), failed_run()])
    side.planned()
    side.say("/ferry apply")
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "defer_put", disk_full)
        side.one()
    said = side.bodies()[-1]
    assert "❌ apply had failures" in said and "`printer-1`" in said.split("Not saved")[1]
    assert apply_status(side) == (failed_status(side), "apply had failures") and side.rows == ["ok", "error"]


@pytest.mark.parametrize("killed", [None, "_not_run_body", "_apply_status"])
def test_an_apply_that_was_not_saved_stops_before_the_next_inventory(two, monkeypatch, killed):
    two.planned()
    two.say("/ferry apply")
    n = len(two.runner.requests)
    with monkeypatch.context() as m:
        m.setattr(two.svc.state, "applied_put", disk_full)
        if killed:
            two.killed_at(m, two.svc, killed)
        else:
            assert two.one()["result"] == "error"
    two.restart()
    assert len(two.runner.requests) == n + 1 and two.rows == ["ok", "error"]
    said = two.bodies()[-1]
    assert "`prod` not run" in said and "`homelab` was applied, but" in said and "Nothing ran against `prod`" in said
    assert "didn't apply cleanly" not in said and sum("`prod` not run" in b for b in two.bodies()) == 1
    assert apply_status(two) == (failed_status(two), UNSAVED_STATUS)
    assert apply_status(two, "prod")[1].startswith("not run: `homelab` was applied, but")


def test_a_plan_with_a_deferred_host_does_not_pass_its_apply_status(kind, repo, tmp_path):
    """apply.auto_pass_unchanged would let the merge through, and nothing would ever catch the host up."""
    (repo / "ferry.yaml").write_text((repo / "ferry.yaml").read_text() + "  auto_pass_unchanged: true\n")
    events, rc = plan_with_deferred()
    same = ([*events[1:-1], ev_stats(**{"ntp-1": stats(ok=5), "printer-1": stats(failures=1)})], rc)
    side = Restartable(kind, repo, tmp_path, runs=[same, applied("ntp-1")])
    side.planned()
    assert apply_status(side) == ("pending", "planned; not applied yet")
    side.say("/ferry apply")
    assert side.one()["ok"] and len(side.runner.requests) == 2 and side.svc.state.defer_rows("homelab")


# ---- every plan and apply is saved as running, with or without a comment ----------------------------

@pytest.fixture
def release(kind, repo, tmp_path):
    """A change into a branch that only ferry.yaml's base_branches names, on a service that never read it."""
    def build(handled):
        if handled:
            (repo / "ferry.yaml").write_text("base_branches: [release]\n" + (repo / "ferry.yaml").read_text())
        side = Restartable(kind, repo, tmp_path)
        if side.gitlab:
            side.w.target = "release"
        else:
            side.w.base = "release"
        side.push_event()
        return side
    return build


@pytest.mark.parametrize("broken", [("open_job", "update_job"), ("open_job",), ("update_job",)])
def test_the_first_automatic_plan_into_a_configured_branch_must_be_saved_too(release, monkeypatch, minted, broken):
    side = release(handled=True)
    with monkeypatch.context() as m:
        for name in broken:
            m.setattr(side.svc.state, name, disk_full)
        result = side.one()
    assert (result["result"], result["error"]) == ("error", "ferry couldn't write its state file")
    assert not side.runner.requests and not minted and side.w.locks.get("homelab") is None
    assert len(side.said) == 1 and "Nothing ran against the hosts" in side.bodies()[0]
    side.say("/ferry plan")
    assert side.one()["ok"]


@pytest.mark.parametrize("where", ["run", "row"])
def test_a_restart_knows_the_first_automatic_plan_into_a_configured_branch(release, monkeypatch, where):
    side = release(handled=True)
    if where == "run":
        side.killed_at(monkeypatch, side.runner, "run")
        assert side.rows == ["running"] and not side.said
    else:
        side.killed_before_the_row_closes(monkeypatch)
    before = side.bodies()
    side.restart()
    if where == "run":
        assert "may have stopped part-way" in side.bodies()[0] and side.rows == ["error"]
    else:
        assert side.bodies() == before and side.rows == ["ok"]


def test_a_change_ferry_does_not_handle_hears_nothing_when_the_file_is_unwritable(release, monkeypatch, caplog):
    side = release(handled=False)
    caplog.set_level("INFO")
    with monkeypatch.context() as m:
        for name in ("open_job", "update_job", "record_job"):
            m.setattr(side.svc.state, name, disk_full)
        side.one()
    assert not side.said and not side.posted and not side.runner.requests
    assert "job plan for #1 not run" in caplog.text


# ---- recovery and something newer ------------------------------------------------------------------

@pytest.fixture
def stopped(kind, repo, tmp_path, monkeypatch):
    """A bare apply stopped at homelab, ferry died before it said that prod didn't run, and the next one can't
    read the comments yet. Everyone may go on."""
    two = Restartable(kind, repo, tmp_path, two=True, runs=[clean_run(), clean_run(), failed_run(), clean_run()])
    two.planned()
    two.say("/ferry apply")
    two.killed_at(monkeypatch, two.svc, "_not_run_body")
    with monkeypatch.context() as m:
        m.setattr(two.svc.vcs, "list_notes", lambda *a: 1 / 0)
        two.restart()
    assert two.svc._unread == {2}
    return two


def again(side):
    side.svc.recover_acks(only=side.svc._unread)
    assert not side.svc._unread


def test_an_inventory_applied_since_is_not_called_not_run(stopped):
    stopped.say("/ferry apply prod")
    assert stopped.one()["ok"]
    before = stopped.bodies()
    again(stopped)
    assert stopped.bodies() == before and stopped.rows == ["ok", "failed", "ok"]
    assert apply_status(stopped, "prod")[0] == "success"
    assert apply_status(stopped) == (failed_status(stopped), "apply had failures")  # its own result still counts


def test_the_inventory_that_stopped_it_was_applied_since(stopped):
    stopped.say("/ferry apply homelab")
    assert stopped.one()["ok"]
    again(stopped)
    assert apply_status(stopped)[0] == "success" and stopped.rows == ["ok", "failed", "ok"]
    assert "`prod` not run" in stopped.bodies()[-1]


@pytest.mark.parametrize("other", [{"action": "apply", "pr": 2}, {"action": "unlock", "pr": 1},
                                   {"action": "apply", "pr": 1, "inventory": "homelab"}])
def test_a_job_that_says_nothing_of_the_inventory_is_nothing_newer(stopped, other):
    stopped.svc.state.record_job({**other, "result": "ok"})
    stopped.svc._pending[99] = Job(**other)
    again(stopped)
    assert "`prod` not run" in stopped.bodies()[-1] and apply_status(stopped, "prod")[1].startswith("not run")


def test_an_inventory_refused_since_keeps_that_status(stopped):
    """A refusal is signed by nothing: the job history knows it."""
    (stopped.w.approved_by if stopped.gitlab else stopped.w.reviews).clear()
    stopped.say("/ferry apply prod")
    assert stopped.one()["result"] == "refused"
    before, status = stopped.bodies(), apply_status(stopped, "prod")
    again(stopped)
    assert status[1].startswith("refused") and apply_status(stopped, "prod") == status and stopped.bodies() == before


@pytest.mark.parametrize("command", ["/ferry apply prod", "/ferry apply", "/ferry plan prod"])
def test_an_inventory_whose_next_job_waits_is_left_to_it(stopped, command):
    stopped.say(command)
    before, n = stopped.bodies(), len(stopped.posted)
    again(stopped)
    assert stopped.bodies() == before
    assert not any("prod" in str(p) for p in stopped.posted[n:]) and stopped.rows[1] == "failed"


def test_an_inventory_whose_next_apply_runs_is_left_to_it(stopped, monkeypatch):
    stopped.say("/ferry apply prod")
    run = stopped.runner.run

    def meanwhile(req):
        again(stopped)
        assert apply_status(stopped, "prod")[1] == "running"
        return run(req)
    monkeypatch.setattr(stopped.runner, "run", meanwhile)
    assert stopped.one()["ok"]
    assert apply_status(stopped, "prod")[0] == "success" and not any("not run" in b for b in stopped.bodies())


def test_a_command_that_arrives_while_recovery_writes_comes_after_it(stopped, monkeypatch):
    """The look for something newer and the write are one step: a job is queued before or after both."""
    seen, real = [], stopped.svc._post_status

    def post(*a):
        seen.append(stopped.svc._enqueue_mutex.locked())
        return real(*a)
    monkeypatch.setattr(stopped.svc, "_post_status", post)
    again(stopped)
    assert seen and all(seen) and "`prod` not run" in stopped.bodies()[-1]


@pytest.mark.parametrize("told", [False, True])
def test_only_the_inventories_nothing_newer_is_known_of_are_named(kind, repo, tmp_path, told):
    two = Restartable(kind, repo, tmp_path, two=True, runs=[clean_run() for _ in range(5)])
    m = {"v": 1, "inventory": "homelab", "sha": two.w.sha, "ok": False, "at": NOW, "job": 1, "end": "failed",
         "not_run": ["prod", "spare"], "stopped_by": "homelab"}
    two.svc.state.open_job({"action": "apply", "pr": 1, "sha": two.w.sha[:12], "started": NOW})
    two.svc.vcs.post_note(1, render.marker("apply", m, two.svc.marker_key()))
    if told:  # ferry died after it had said so, of both
        two.svc.vcs.post_note(1, two.svc._not_run_body(["prod", "spare"], "homelab", "didn't apply cleanly"))
    two.say("/ferry apply prod")
    two.svc.recover_acks()
    said = [b for b in two.bodies() if "not run" in b]
    assert len(said) == 1 and "`spare`" in said[0] and ("`prod`" in said[0]) == told
    assert apply_status(two, "spare")[1] == "not run: `homelab` didn't apply cleanly"
    n = len(two.said)
    two.svc.state.update_job(1, {"result": "running"})  # closing it failed: nothing is said twice
    two.svc.recover_acks()
    assert len(two.said) == n


def test_a_dead_job_that_only_waited_is_nothing_newer(two, monkeypatch):
    """Both died: the bare apply that stopped at homelab, and an apply of prod still in the queue."""
    two.runner.queue[2:3] = [failed_run()]
    two.planned()
    two.say("/ferry apply")
    two.say("/ferry apply prod")
    two.killed_at(monkeypatch, two.svc, "_apply_status")
    two.restart()
    assert two.rows == ["ok", "failed", "error"]
    assert apply_status(two, "prod")[1] == "not run: `homelab` didn't apply cleanly"


# ---- "running" is really in the file ----------------------------------------------------------------

@pytest.mark.parametrize("action", ["plan", "apply"])
def test_a_job_whose_row_is_gone_does_not_start(side, minted, action):
    if action == "apply":
        side.planned()
    runs, creds = len(side.runner.requests), len(minted)
    side.say(f"/ferry {action}")
    with closing(sqlite3.connect(side.db, isolation_level=None)) as db:
        db.execute("DELETE FROM jobs WHERE result = 'queued'")
    assert side.one()["result"] == "error"
    assert len(side.runner.requests) == runs and len(minted) == creds
    assert "Nothing ran against the hosts" in side.bodies()[-1]


def test_a_short_history_keeps_the_rows_of_waiting_and_running_jobs(side, monkeypatch):
    side.svc.state = SQLiteState(side.db, job_history=1)
    side.planned()
    side.say("/ferry apply")
    side.say("/ferry apply homelab")
    side.say("/ferry unlock")
    run, seen = side.runner.run, []

    def running(req):
        seen.append([r["result"] for r in side.svc.state.unfinished_jobs()])
        side.svc.state.record_job({"action": "drift", "result": "ok"})
        return run(req)
    monkeypatch.setattr(side.runner, "run", running)
    assert side.one()["ok"] and side.one()["ok"]
    assert seen == [["running", "queued", "queued"], ["running", "queued"]]


@pytest.mark.parametrize("make", [lambda p, n: MemoryState(n), lambda p, n: SQLiteState(p / "s.db", n)])
def test_the_history_keeps_its_length_and_every_unfinished_job(tmp_path, make):
    st = make(tmp_path, 3)
    opened = [st.open_job({"action": "plan"}) for _ in range(5)]
    done = [st.record_job({"action": "drift", "result": "ok"}) for _ in range(10)]
    assert [r["id"] for r in st.unfinished_jobs()] == opened
    assert [j["id"] for j in st.jobs(100)] == done[:-4:-1]
    for i in opened:
        st.update_job(i, {"result": "ok"})
    st.open_job({"action": "plan"})
    assert [j["id"] for j in st.jobs(100)] == done[:-4:-1] and len(st.unfinished_jobs()) == 1
    for missing in (opened[0], 999):
        with pytest.raises(LookupError):
            st.update_job(missing, {"result": "running"})


# ---- what recovery itself couldn't do ---------------------------------------------------------------

def test_a_job_that_could_not_be_told_about_stays_open(side, monkeypatch):
    side.planned()
    side.say("/ferry apply")
    side.killed_at(monkeypatch, side.runner, "run")
    with monkeypatch.context() as m:
        for name in ("edit_note", "post_note"):
            m.setattr(side.svc.vcs, name, lambda *a: 1 / 0)
        side.restart()
        assert side.svc._unread == {2} and side.rows == ["ok", "running"]
    again(side)
    assert "may have stopped part-way" in side.bodies()[-1] and side.rows == ["ok", "error"]


def test_a_change_that_takes_no_comments_does_not_keep_its_job_open(side, monkeypatch):
    side.planned()
    side.say("/ferry apply")
    side.killed_at(monkeypatch, side.runner, "run")

    class Locked(Exception):
        status = 403

    def refuse(*a):
        raise Locked
    for name in ("edit_note", "post_note"):
        monkeypatch.setattr(side.svc.vcs, name, refuse)
    side.restart()
    assert not side.svc._unread and side.rows == ["ok", "error"]


def test_rows_that_could_not_be_read_at_the_start_are_read_later(side, monkeypatch):
    side.say("/ferry plan")
    side.killed_at(monkeypatch, side.runner, "run")
    side.restart(recover=False)
    now = [NOW]
    side.svc.clock = lambda: now[0]
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "unfinished_jobs", disk_full)
        side.svc.recover_acks()
    stop = side.svc.stopping
    monkeypatch.setattr(side.svc.jobs, "get", lambda timeout: stop.set() or None)
    now[0] += 61
    side.svc.worker(stop)
    assert side.rows == ["error"] and "may have stopped part-way" in side.bodies()[-1]


@pytest.mark.parametrize("acked", [True, False])
def test_a_waiting_job_that_could_not_be_told_of_the_stop_hears_it_from_the_next_start(side, monkeypatch, acked):
    side.planned()
    with monkeypatch.context() as m:
        if not acked:
            m.setattr(side.svc.vcs, "post_note", lambda *a: 1 / 0)
        side.say("/ferry apply")
        m.setattr(side.svc.vcs, "edit_note", lambda *a: 1 / 0)
        side.svc.stopping.set()
        side.svc.tell_waiting()
    assert side.rows == ["ok", "queued"]
    if acked:
        assert apply_status(side)[1] == "ferry stopped before this ran"
    side.svc.stopping = type(side.svc.stopping)()
    side.restart()
    assert "restarted before this job ran. Nothing ran" in side.bodies()[-1] and side.rows == ["ok", "error"]


@pytest.mark.parametrize("by", ["the next job", "the worker"])
def test_a_job_whose_end_could_not_be_saved_is_closed_once_it_can(side, monkeypatch, by):
    """Found in the lab: a restart much later told its change that it had come before the job."""
    side.planned()
    with monkeypatch.context() as m:
        m.setattr(side.svc.vcs, "post_note", lambda *a: 1 / 0)  # no ack
        side.say("/ferry apply")
    now = [NOW]
    side.svc.clock = lambda: now[0]
    with monkeypatch.context() as m:
        m.setattr(side.svc.state, "update_job", disk_full)
        assert side.one()["result"] == "error"
    assert side.rows == ["ok", "queued"]
    said = side.bodies()
    side.svc.recover_acks()  # rows that couldn't be read at the start: this one isn't of the last run
    assert side.bodies() == said and side.rows == ["ok", "queued"]
    if by == "the next job":
        side.say("/ferry apply")
        assert side.one()["ok"] and side.rows == ["ok", "error", "ok"]
    else:
        stop = side.svc.stopping
        monkeypatch.setattr(side.svc.jobs, "get", lambda timeout: stop.set() or None)
        side.svc.worker(stop)
        assert side.rows == ["ok", "queued"]  # not every second
        now[0] += 61
        stop.clear()
        monkeypatch.setattr(side.svc.state, "update_job", disk_full)
        side.svc.worker(stop)  # still full: the worker lives on
        monkeypatch.undo()
        now[0] += 61
        stop.clear()
        monkeypatch.setattr(side.svc.jobs, "get", lambda timeout: stop.set() or None)
        side.svc.worker(stop)
        assert side.rows == ["ok", "error"]
    before = side.bodies()
    side.restart()
    assert side.bodies() == before


def test_a_row_that_is_gone_at_the_end_does_not_hold_up_the_others(side, monkeypatch):
    side.say("/ferry plan")
    run = side.runner.run

    def lost(req):
        with closing(sqlite3.connect(side.db, isolation_level=None)) as db:
            db.execute("DELETE FROM jobs")
        return run(req)
    monkeypatch.setattr(side.runner, "run", lost)
    assert side.one()["ok"] and side.svc._unclosed == {}
