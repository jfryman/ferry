"""A kill of `ferry serve` and what the next one says about it (#194). The state is the real SQLite file, the
"next one" a second service on it, and the kill a BaseException at the point in question: nothing after it runs
except `finally`. Every case runs against both backends."""

import json
import sqlite3
from contextlib import closing

import pytest
from fakes import ev_stats, stats
from test_catchup import applied, plan_with_deferred
from test_gitlab_service import P as GL_P
from test_service import NOW, R, clean_run, count_credentials, failed_run
from test_shared_plans import Side

from ferry import render
from ferry.audit import AuditSink, AuditStore
from ferry.engine import Engine
from ferry.locks import SQLiteLocks
from ferry.service import AUTO_PASS
from ferry.state import SQLiteState


class Killed(BaseException):
    pass


class Restartable(Side):
    def __init__(self, kind, repo, tmp_path, **kw):
        super().__init__(kind, repo, tmp_path, **kw)
        self.db = tmp_path / "w/state/locks.db"
        self.svc.state = SQLiteState(self.db)
        self.svc.state.saw_head(1, self.w.sha, NOW - 120)
        self.posted = []
        routes = self.w.gl.routes if self.gitlab else self.w.gh.routes
        routes[("POST", f"{GL_P if self.gitlab else R}/statuses/{self.w.sha}")] = (
            lambda q, d: (self.posted.append(d) or 201, d))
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
    assert side.rows == ["ok", "ok", "error"] and len(side.posted) == n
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
