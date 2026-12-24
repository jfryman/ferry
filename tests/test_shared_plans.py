"""Shared plans (#136), attacked: what the second person sees, and what an apply may stand on.
Every case runs against both backends."""

import pytest
from test_gitlab_service import MR as GL_MR
from test_gitlab_service import World as GitLabWorld
from test_service import R, World, clean_run, failed_run, git

from ferry.locks import new_lock

SHARED = (202, "plan already queued or running")
QUEUED = (202, "plan queued")


class Side:
    """One change on one code host: the few things these tests do to it."""

    def __init__(self, kind, repo, tmp_path, two=False, runs=None):
        self.gitlab, self.repo, self.remote = kind == "gitlab", repo, tmp_path / "w/remote.git"
        if two:
            (repo / "inventories/prod").mkdir(parents=True)
            (repo / "inventories/prod/hosts.yml").write_text("all: {hosts: {ntp-1: {}}}\n")
            (repo / "ferry.yaml").write_text(
                "inventories:\n  - {name: homelab, path: inventories/homelab}\n"
                "  - {name: prod, path: inventories/prod}\n"
                "policy:\n  check_mode_false_allow: ['roles/printer_guard/**']\n"
                "apply:\n  max_plan_age_hours: 24\n")
        self.w = (GitLabWorld if self.gitlab else World)(
            repo, tmp_path / "w", runs=runs or [clean_run() for _ in range(4)])
        if two:
            names = [f"inventories/{i}/host_vars/ntp-1.yml" for i in ("homelab", "prod")]
            if self.gitlab:
                self.w.gl.routes[("GET", f"{GL_MR}/diffs")] = [{"old_path": n, "new_path": n} for n in names]
            else:
                self.w.gh.routes[("GET", f"{R}/pulls/1/files")] = [{"filename": n} for n in names]
        self.svc, self.runner = self.w.svc, self.w.runner
        self.first, self.second = ("alice", "bob") if self.gitlab else ("james", "pip")

    @property
    def said(self):
        return self.w.notes if self.gitlab else self.w.comments

    def say(self, command, user=None):
        event = (self.w.note_event if self.gitlab else self.w.comment_event)(command, user=user or self.first)
        return self.w.deliver("Note Hook" if self.gitlab else "issue_comment", event)

    def push_event(self):
        if self.gitlab:
            return self.w.deliver("Merge Request Hook", self.w.mr_event("update", oldrev="c" * 40))
        return self.w.deliver("pull_request", self.w.pr_event("synchronize", at="2027-01-15T07:59:30Z"))

    def force_push(self, sha=None):
        """Rewrite the change's commit on the remote (or go back to `sha`), and send the event."""
        if sha is None:
            git(self.repo, "commit", "-q", "--amend", "-m", "rewritten")
            sha = git(self.repo, "rev-parse", "HEAD")
            git(self.repo, "push", "-q", "-f", str(self.remote), "HEAD:refs/heads/feature")
        git(self.remote, "update-ref", "refs/merge-requests/1/head" if self.gitlab else "refs/pull/1/head", sha)
        self.w.sha = sha
        if self.gitlab:
            self.w.gl.routes[("GET", f"{GL_MR}/versions")] = [
                {"head_commit_sha": sha, "created_at": "2026-11-20T12:00:00.000Z"}]
        return self.push_event()

    def approve(self):
        if self.gitlab:
            self.w.approved_by.append({"user": {"username": "alice"}})
        else:
            self.w.reviews.append({"user": {"login": "james"}, "state": "APPROVED", "commit_id": self.w.sha})

    def one(self):
        return self.svc.run_job(self.svc.jobs.get_nowait())

    def linked(self):
        """The comment the newest reply links to, as it reads now."""
        body = [c["body"] for c in self.said if "also covers your request" in c["body"]][-1]
        ident = int(body.split("#note_" if self.gitlab else "#issuecomment-")[1].split(")")[0])
        return next(c["body"] for c in self.said if c["id"] == ident)


@pytest.fixture(params=["github", "gitlab"])
def kind(request):
    return request.param


@pytest.fixture
def side(kind, repo, tmp_path):
    return Side(kind, repo, tmp_path)


# ---- who may share ------------------------------------------------------------------------------

def test_someone_without_write_access_gets_the_refusal_not_the_plan(side):
    assert side.say("/ferry plan") == QUEUED
    status, text = side.say("/ferry plan", user="mallory")
    assert status == 202 and text.startswith("plan refused: no ")
    assert "mallory" in side.said[-1]["body"] and "covers" not in side.said[-1]["body"]
    assert side.svc.jobs.qsize() == 1


def test_a_second_writer_is_named_and_linked_and_the_record_keeps_the_first(side):
    side.say("/ferry plan")
    assert side.say("/ferry plan", user=side.second) == SHARED
    assert side.second in side.said[-1]["body"]
    assert side.one()["ok"] and "ferry plan" in side.linked().lower()
    assert [j["user"] for j in side.svc.state.jobs(5)] == [side.first]


# ---- which commit -------------------------------------------------------------------------------

def test_a_force_push_is_never_covered_and_never_applied_on_the_old_plan(side):
    side.say("/ferry plan")
    first = side.svc.jobs.get_nowait()
    old = side.w.sha
    run = side.runner.run

    def pushed_meanwhile(req):  # the first plan is on the hosts when the head moves
        side.runner.run = run
        out = run(req)
        assert side.force_push() == QUEUED and side.w.sha != old
        assert side.say("/ferry plan", user=side.second) == SHARED  # the new head's plan, not the old one's
        return out

    side.runner.run = pushed_meanwhile
    side.svc.run_job(first)
    side.approve()
    planned = side.svc.jobs.get_nowait()
    assert planned.sha == side.w.sha
    side.say("/ferry apply")  # before the new head's plan has run
    before = len(side.runner.requests)
    applied = side.one()
    assert not applied["ok"] and len(side.runner.requests) == before
    assert old[:8] in str(applied["inventories"]) and "not the" in str(applied["inventories"])


def test_the_head_going_away_and_back_plans_again(side):
    old = side.w.sha
    side.say("/ferry plan")
    assert side.force_push() == QUEUED
    assert side.force_push(old) == QUEUED  # behind another head's plan: that record would be the newest
    assert [j.sha == old for j in side.svc.jobs.queue] == [True, False, True]


# ---- what lies between --------------------------------------------------------------------------

def test_a_waiting_apply_is_never_jumped(side):
    side.say("/ferry plan")
    side.say("/ferry apply")
    assert side.say("/ferry plan", user=side.second) == QUEUED
    assert [j.action for j in side.svc.jobs.queue] == ["plan", "apply", "plan"]


def test_after_an_unlock_a_plan_is_new_and_the_old_one_does_not_apply(side):
    side.say("/ferry plan")
    side.say("/ferry unlock")
    assert side.say("/ferry plan", user=side.second) == QUEUED
    side.approve()
    side.one(), side.one()
    ran = len(side.runner.requests)
    side.say("/ferry apply")
    side.svc.jobs.queue.rotate(1)  # the apply before the second plan
    applied = side.one()
    assert not applied["ok"] and len(side.runner.requests) == ran and "unlock" in str(applied["inventories"])


@pytest.mark.parametrize("held, asked", [
    ("plan --limit ntp-1", "plan"), ("plan", "plan --limit ntp-1"), ("plan --tags dns", "plan"),
    ("plan", "plan --skip-tags dns"), ("plan --tags dns", "plan --tags ntp"), ("plan homelab", "plan")])
def test_other_options_are_another_plan(side, held, asked):
    assert side.say(f"/ferry {held}") == QUEUED
    assert side.say(f"/ferry {asked}") == QUEUED


# ---- the first plan goes wrong ------------------------------------------------------------------

def test_a_failed_plan_shows_at_the_link_and_nothing_applies_on_it(kind, repo, tmp_path):
    side = Side(kind, repo, tmp_path, runs=[failed_run(), clean_run()])
    side.say("/ferry plan")
    side.say("/ferry plan", user=side.second)
    assert not side.one()["ok"]
    assert "failed" in side.linked().lower()
    side.approve()
    side.say("/ferry apply")
    assert not side.one()["ok"] and len(side.runner.requests) == 1
    assert side.say("/ferry plan", user=side.second) == QUEUED


def test_a_crash_in_the_plan_shows_at_the_link_and_frees_the_slot(side, monkeypatch):
    side.say("/ferry plan")
    side.say("/ferry plan", user=side.second)
    with monkeypatch.context() as m:
        m.setattr(side.svc, "_plan_or_apply", lambda job: 1 / 0)
        assert side.one()["result"] == "error"
    assert "ZeroDivisionError" in side.linked()
    assert side.say("/ferry plan", user=side.second) == QUEUED


def test_a_job_that_kills_the_worker_covers_nobody_afterwards(side, monkeypatch):
    side.say("/ferry plan")

    def die(job):
        raise SystemExit

    with monkeypatch.context() as m:
        m.setattr(side.svc, "_run_job", die)
        with pytest.raises(SystemExit):
            side.one()
    assert side.say("/ferry plan", user=side.second) == QUEUED


def test_a_restart_says_so_at_the_link_and_covers_nobody(side):
    side.say("/ferry plan")
    side.say("/ferry plan", user=side.second)
    side.svc.__post_init__()  # a new process on the same state
    side.svc.recover_acks()
    assert "Nothing ran" in side.linked() and "restarted" in side.linked()
    assert side.say("/ferry plan", user=side.second) == QUEUED


# ---- told "covered", and not covered ------------------------------------------------------------

def test_a_person_sharing_an_automatic_plan_gets_it_with_autoplan_switched_off(side, tmp_path):
    side.svc.settings.switch_dir = str(tmp_path / "switch")
    (tmp_path / "switch").mkdir()
    assert side.push_event() == QUEUED
    assert side.say("/ferry plan") == SHARED
    (tmp_path / "switch/disable-autoplan").write_text("")
    assert side.one()["skipped"] is True
    assert "switched off" in side.linked()
    [own] = side.svc.jobs.queue  # what they were told covers them didn't run, so their own request does
    assert (own.user, own.pinned) == (side.first, True)
    assert side.one()["ok"] and len(side.runner.requests) == 1


def test_an_automatic_plan_nobody_asked_for_is_still_skipped(side, tmp_path):
    side.svc.settings.switch_dir = str(tmp_path / "switch")
    (tmp_path / "switch").mkdir()
    side.push_event()
    (tmp_path / "switch/disable-autoplan").write_text("")
    assert side.one()["skipped"] is True and not side.runner.requests


def test_an_inventory_that_does_not_exist_still_says_so(side):
    side.say("/ferry plan")
    side.say("/ferry plan homelb", user=side.second)
    while not side.svc.jobs.empty():
        side.one()
    assert "homelb" in side.said[-1]["body"] and "covers" not in side.said[-1]["body"]


def test_a_named_plan_is_not_lost_when_the_whole_plan_stops_at_another_inventory(kind, repo, tmp_path):
    side = Side(kind, repo, tmp_path, two=True)
    side.w.locks.try_acquire(new_lock("homelab", "run:1", "0" * 40, "someone"))
    side.push_event()
    side.say("/ferry plan prod")
    while not side.svc.jobs.empty():
        side.one()
    assert len(side.runner.requests) == 1, side.linked()  # prod is free: whoever asked for it gets it


def test_a_request_after_an_inventorys_result_is_a_new_plan(kind, repo, tmp_path):
    """homelab failed and says so while prod still runs. Someone fixes the host and asks again."""
    side = Side(kind, repo, tmp_path, two=True, runs=[failed_run(), clean_run(), clean_run()])
    side.say("/ferry plan")
    run, answers = side.runner.run, []

    def asked_during_prod(req):
        if len(side.runner.requests) == 1:
            answers.append(side.say("/ferry plan homelab", user=side.second))
        return run(req)

    side.runner.run = asked_during_prod
    side.one()
    assert answers == [QUEUED]


def test_a_link_that_cannot_be_posted_is_not_a_lost_request(side, monkeypatch):
    side.say("/ferry plan")
    post = side.svc.vcs.post_note

    def flaky(number, body):
        if "covers" in body:
            raise OSError("code host unavailable")
        return post(number, body)

    monkeypatch.setattr(side.svc.vcs, "post_note", flaky)
    assert side.say("/ferry plan", user=side.second) == QUEUED


def test_an_automatic_event_shares_without_a_word(side):
    side.say("/ferry plan")
    n = len(side.said)
    assert side.push_event() == SHARED and len(side.said) == n


def test_a_request_shared_with_a_plan_of_a_head_that_moved_is_told_so(side):
    side.push_event()
    side.say("/ferry plan", user=side.second)
    side.force_push()
    side.one()
    assert [(j.user, j.pinned) for j in side.svc.jobs.queue][-1] == (side.second, True)
    while not side.svc.jobs.empty():
        side.one()
    assert any("head moved" in c["body"] for c in side.said)
    assert len(side.runner.requests) == 1  # the new head's own plan, nothing for the old one


def test_a_full_queue_after_a_skipped_plan_is_said(side, tmp_path):
    side.svc.settings.max_queued_jobs = 2
    side.svc.settings.switch_dir = str(tmp_path / "switch")
    (tmp_path / "switch").mkdir()
    side.svc.__post_init__()
    side.push_event()
    side.say("/ferry plan")
    (tmp_path / "switch/disable-autoplan").write_text("")
    waiting = side.svc.jobs.get_nowait()
    side.say("/ferry unlock"), side.say("/ferry unlock")  # every place is taken
    side.svc.run_job(waiting)
    assert "queue is full" in side.said[-1]["body"]


@pytest.mark.parametrize("end", ["retry", "moved", "full"])
def test_three_waiters_after_a_skipped_plan(side, tmp_path, end):
    side.svc.settings.max_queued_jobs = 2
    side.svc.settings.switch_dir = str(tmp_path / "switch")
    (tmp_path / "switch").mkdir()
    side.svc.__post_init__()
    side.push_event()
    for user in (side.first, side.second, side.first):
        assert side.say("/ferry plan", user=user) == SHARED
    waiting = side.svc.jobs.get_nowait()
    if end == "moved":
        side.force_push()
    else:
        (tmp_path / "switch/disable-autoplan").write_text("")
    if end == "full":
        for _ in range(2):
            side.say("/ferry unlock")
    side.svc.run_job(waiting)
    if end == "full":
        assert sum("queue is full" in c["body"] for c in side.said) == 3
        return
    assert side.svc.jobs.qsize() == (2 if end == "moved" else 1)
    for _ in range(4):
        if side.svc.jobs.empty():
            break
        side.one()
    assert side.svc.jobs.empty()
    assert len(side.runner.requests) == 1
    assert all("](http" in c["body"] for c in side.said if "also covers" in c["body"])
