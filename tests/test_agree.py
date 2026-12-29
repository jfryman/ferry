"""A change's comment, its commit statuses and its job's page lead to each other and say the same: every reason
why nothing ran carries the link (#211), a status that a restart cut off ends (#202), and what GitLab makes of
an apply that waits (#212). Everything runs against both code hosts."""

import logging
from dataclasses import replace

import pytest
from fakes import ev_stats, stats
from test_job_page import BASE, JOB_LINK, Watched, watched  # noqa: F401 (a fixture)
from test_restart import CUT, Killed, Restartable, disk_full
from test_service import NOW, clean_run, failed_run

from ferry import render
from ferry.engine import Engine
from ferry.locks import new_lock
from ferry.service import AUTO_PASS
from ferry.state import SQLiteState
from ferry.vcs.base import Note
from ferry.vcs.github import GitHubError
from ferry.workspace import CheckoutError

PLAN, APPLY = "ferry/plan: homelab", "ferry/apply: homelab"
PLANNED = ("pending", "planned; not applied yet")


@pytest.fixture(params=["github", "gitlab"])
def kind(request):
    return request.param


# ---- why nothing ran, with the link (#211) ---------------------------------------------------------

def change(w, m, **fields):
    """The change is read as it is by now: something happened while the job waited."""
    real = w.svc.vcs.get_change_request
    m.setattr(w.svc.vcs, "get_change_request", lambda n: replace(real(n), **fields))


def raises(error):
    def boom(*a, **kw):
        raise error
    return boom


def locked(w, m):
    w.w.locks.try_acquire(new_lock("homelab", "run:alice", "0" * 40, "alice"))


def policy(w, m):
    m.setattr(Engine, "policy_check", lambda self: ["static policy violation"])


def untouched(w, m):
    for key in [k for k in w.api.routes if k[1].endswith(("/pulls/1/files", "/merge_requests/1/diffs"))]:
        w.api.routes[key] = [{"old_path": "README.md", "new_path": "README.md", "filename": "README.md"}]


def rebased(w, m):
    m.setattr(w.svc, "_auto_rebase", lambda cfg, cr, job: (
        w.svc._post_result(job, job.pr, "### ferry: rebased onto `main`\n\nwhy"), {"ok": False, "skipped": True})[1])


WHY = {  # what happens before the job starts, and what its comment then says
    "locked": (locked, "is locked by"),
    "policy": (policy, "policy check failed"),
    "refused": (lambda w, m: None, "refused"),  # an apply without an approval
    "head moved": (lambda w, m: change(w, m, head_sha="d" * 40), "head moved from"),
    "commit gone": (lambda w, m: m.setattr(w.svc.workspace, "pull_request", raises(CheckoutError("no such commit"))),
                    "no such commit"),
    "closed": (lambda w, m: change(w, m, state="closed"), "is closed"),
    "other base": (lambda w, m: change(w, m, target_branch="other"), "targets `other`"),
    "switched off": (lambda w, m: m.setattr(w.svc, "_disabled", lambda a: f"{a} is off"), "is off"),
    "tags": (lambda w, m: m.setattr(w.svc, "_tags_refusal", lambda *a: "no such tag"), "no such tag"),
    "not saved": (lambda w, m: m.setattr(w.svc.state, "update_job", disk_full), "couldn't write its state file"),
    "error": (lambda w, m: m.setattr(w.svc, "_collections", raises(RuntimeError("boom"))), "couldn't finish"),
    "rebased": (rebased, "rebased onto"),
    "nothing to plan": (untouched, "Nothing to plan"),
}


@pytest.mark.parametrize("action,case", [(a, c) for c in WHY for a in ("plan", "apply") if (a, c) not in
                                         {("plan", "refused"), ("apply", "nothing to plan"), ("apply", "policy"),
                                          ("apply", "locked")}])
def test_why_nothing_ran_comes_with_the_jobs_link(watched, monkeypatch, action, case):  # noqa: F811
    w = watched()
    if action == "apply":
        w.say("/ferry plan")
        assert w.one()["ok"]
        if case != "refused":
            w.approve()
    ran, before = len(w.runner.requests), w.comment_calls()
    w.say(f"/ferry {action}")
    pid = w.link()
    happens, words = WHY[case]
    with monkeypatch.context() as m:
        happens(w, m)
        w.one()
    assert len(w.runner.requests) == ran
    body = w.said[-1]["body"]
    assert words in body and JOB_LINK.findall(body) == [pid] and body.count("Details: ") == 1
    # The link has a line of its own, the last one but for a signed marker.
    rest = body.split(f"\n\nDetails: {BASE}/runs/job/{pid}")[1]
    assert bool(rest) == (render.trusted_marker(body, w.svc.marker_key()) is not None) == (case == "nothing to plan")
    assert w.ended(pid)
    # As before: one comment, edited when the job starts (not if that can't be saved) and with its end.
    new, edits = (a - b for a, b in zip(w.comment_calls(), before))
    assert (new, edits) == (1, 1 if case == "not saved" else 2)


def test_a_refusal_without_a_page_reads_as_before(watched, monkeypatch):  # noqa: F811
    w = watched(pages=False)
    locked(w, monkeypatch)
    w.say("/ferry plan")
    w.one()
    assert w.said[-1]["body"] == "### ferry plan: not run\n\ninventory `homelab` is locked by an operator run (`run:alice`)"


@pytest.mark.parametrize("killed", [False, True])
def test_not_run_after_a_failure_links_the_job_too(watched, monkeypatch, killed):  # noqa: F811
    w = watched(two=True, runs=[clean_run(), clean_run(), failed_run()])
    w.planned()
    w.say("/ferry apply")
    pid = w.link()
    if killed:
        w.killed_at(monkeypatch, w.svc, "_not_run_body")
        w.restart()
    else:
        w.one()
    body = w.said[-1]["body"]
    assert "`prod` not run" in body.splitlines()[0] and body.endswith(f"\n\nDetails: {BASE}/runs/job/{pid}")


def test_a_request_whose_shared_plan_didnt_run_links_that_plans_page(watched, monkeypatch):  # noqa: F811
    w = watched()
    w.say("/ferry plan")
    pid = w.link()
    w.say("/ferry plan", user=w.second)  # the same plan covers it
    monkeypatch.setattr(w.svc, "_enqueue", lambda *a, **kw: (503, "queue full"))
    change(w, monkeypatch, state="closed")
    w.one()
    body = w.said[-1]["body"]
    assert "The plan that covered this request didn't run" in body and JOB_LINK.findall(body) == [pid]


# ---- an apply that waits (#212) --------------------------------------------------------------------

def test_the_status_of_an_apply_that_waits(watched, caplog):  # noqa: F811
    """GitHub takes the new text and link. GitLab refuses pending on pending, whatever else is new: the plan's
    text and link stay, still true, and no state in between passes or fails a gate."""
    w = watched()
    w.planned()
    plan = w.host.held[APPLY]["target_url"]
    caplog.set_level(logging.INFO, "ferry")
    n = len(w.posted)
    w.say("/ferry apply")
    pid = w.link()
    assert JOB_LINK.findall(w.said[-1]["body"]) == [pid]  # the comment leads to it on both
    if w.gitlab:
        assert w.host.says(APPLY) == PLANNED and w.host.held[APPLY]["target_url"] == plan
        assert w.posted[n:] == [] and w.host.refused[-1]["description"] == "queued"
        assert f"GitLab kept the commit status {APPLY}" in caplog.text
    else:
        assert w.host.says(APPLY) == ("pending", "queued")
        assert w.host.held[APPLY]["target_url"] == f"{BASE}/runs/job/{pid}"
    during = []
    w.on_run(lambda: during.append(dict(w.host.held[APPLY])))
    assert w.one()["ok"]
    [d] = during
    assert (d["description"], d["target_url"]) == ("running", f"{BASE}/runs/job/{pid}")
    assert {p["state"] for p in w.posted[n:-1]} <= {"pending", "running"}
    assert w.host.says(APPLY)[0] == "success"


# ---- a status that a restart cut off (#202) ---------------------------------------------------------

@pytest.fixture(params=[True, False], ids=["pages", "no_pages"])
def cut(request, watched):  # noqa: F811
    """With and without audit pages: a status's link must not be needed to know whose it is."""
    return lambda **kw: watched(pages=request.param, **kw)


def queued(gitlab):
    return ("canceled" if gitlab else "failure", "ferry stopped before this ran")


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_the_status_of_a_job_that_was_cut_off_ends(cut, monkeypatch, action):
    w = cut()
    if action == "apply":
        w.planned()
    plan = len(w.posted)
    w.say(f"/ferry {action}")
    before = w.comment_calls()
    w.killed_at(monkeypatch, w.runner, "run")
    name = f"ferry/{action}: homelab"
    assert w.host.says(name)[1] == "running"
    w.restart()
    assert w.host.says(name) == CUT[w.gitlab][action] and w.host.held[name]["sha"] == w.w.sha
    if w.svc.audit is not None:
        pid = w.link()
        assert w.host.held[name]["target_url"] == f"{BASE}/runs/job/{pid}"
        w.agree(pid, "ferry restarted while this job ran")
    assert "success" not in [p["state"] for p in w.posted[plan:]] and w.rows[-1] == "error"
    n, calls = len(w.posted), w.comment_calls()
    assert calls[0] == before[0]  # no comment for it
    w.restart()  # nothing is left to say
    assert (len(w.posted), w.comment_calls()) == (n, calls)
    if action == "plan":  # and the next one sets it again
        w.say("/ferry plan")
        assert w.one()["ok"] and w.host.says(name)[0] == "success"


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_inventories_without_a_result_end_and_the_others_keep_theirs(cut, monkeypatch, action):
    w = cut(two=True)
    if action == "apply":
        w.planned()
    w.svc._inventories = ("homelab", "prod")
    w.say(f"/ferry {action}")
    real, runs = w.runner.run, []

    def run(req):
        runs.append(req)
        if len(runs) == 2:
            raise Killed
        return real(req)
    with monkeypatch.context() as m:
        m.setattr(w.runner, "run", run)
        with pytest.raises(Killed):
            w.one()
    first = dict(w.host.held[f"ferry/{action}: homelab"])
    assert first["state"] == "success" and w.host.says(f"ferry/{action}: prod")[1] == "running"
    w.restart()
    assert w.host.held[f"ferry/{action}: homelab"] == first
    assert w.host.says(f"ferry/{action}: prod") == CUT[w.gitlab][action]
    if action == "plan":
        assert w.host.says(APPLY) == PLANNED  # what the finished plan said of the apply stays


def test_a_job_that_never_ran_is_canceled_and_a_plan_that_stands_keeps_its_word(cut):
    w = cut()
    w.planned()
    w.say("/ferry apply")
    w.say("/ferry plan --limit ntp-1")
    w.restart()  # both waited; no stop told them
    assert w.host.says(PLAN) == queued(w.gitlab)
    # On GitLab the waiting apply never got its own status (#212): the plan's still stands there.
    assert w.host.says(APPLY) == (PLANNED if w.gitlab else queued(w.gitlab))
    assert w.rows == ["ok", "error", "error"]


def test_a_newer_job_keeps_its_status(cut, monkeypatch):
    """The change couldn't be read at the start. A newer plan came in before it could."""
    w = cut()
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.runner, "run")
    with monkeypatch.context() as m:
        m.setattr(w.svc.vcs, "list_notes", raises(ConnectionError("down")))
        w.restart()
    assert w.host.says(PLAN)[1] == "running"  # nothing is said before the change can be told
    w.svc._inventories = ("homelab",)
    w.say("/ferry plan")
    waits = dict(w.host.held[PLAN])
    w.svc.recover_acks()
    assert w.host.held[PLAN] == waits and w.rows == ["error", "queued"]
    assert w.one()["ok"]
    assert w.host.says(PLAN) == ("success", "plan is clean")
    done, n = dict(w.host.held[PLAN]), len(w.posted)
    w.restart()
    assert w.host.held[PLAN] == done and len(w.posted) == n


def test_two_jobs_that_were_cut_off_each_end_their_own(cut, monkeypatch):
    w = cut()
    w.svc._inventories = ("homelab",)
    w.say("/ferry plan")
    waiting = []

    def die(req):
        w.say("/ferry plan --limit ntp-1")
        waiting.append(w.host.says(PLAN)[1])
        raise Killed
    with monkeypatch.context() as m:
        m.setattr(w.runner, "run", die)
        with pytest.raises(Killed):
            w.one()
    assert waiting == ["running" if w.gitlab else "queued"]  # GitLab: running stays running
    w.restart()
    assert w.host.says(PLAN) == (CUT[True]["plan"] if w.gitlab else queued(False))
    if w.svc.audit is not None:
        assert w.host.held[PLAN]["target_url"] == f"{BASE}/runs/job/{w.link(0 if w.gitlab else 1)}"
    assert w.rows == ["error", "error"]


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("status,again", [(502, True), (429, True), (403, False)])
def test_a_code_host_that_cant_take_the_status_now(cut, monkeypatch, method, status, again):
    w = cut()
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.runner, "run")
    w.host.down[method] = status
    w.restart()
    assert "may have stopped part-way" in w.said[-1]["body"]  # the comment never waits for the status
    assert w.rows == ["running" if again else "error"]
    bodies, calls = w.bodies(), w.comment_calls()
    w.host.down.clear()
    w.svc.recover_acks()
    assert w.bodies() == bodies and w.comment_calls() == calls and w.rows == ["error"]
    assert w.host.says(PLAN) == (CUT[w.gitlab]["plan"] if again else w.host.says(PLAN))
    if w.svc.audit is not None:
        assert "ferry restarted while this job ran" in w.text(w.link())


def test_a_status_that_someone_else_posted_is_left_alone_on_gitlab(repo, tmp_path, monkeypatch):
    """ferry can't change it: GitLab would add one of ferry's own beside it."""
    w = Restartable("gitlab", repo, tmp_path)
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.runner, "run")
    w.host.held["ferry/plan: other"] = {**w.host.held[PLAN], "author": "mallory"}
    w.restart()
    assert w.host.says("ferry/plan: other")[1] == "running" and w.host.says(PLAN) == CUT[True]["plan"]


def test_without_commit_statuses_none_is_read(cut, monkeypatch):
    w = cut()
    w.svc.settings.commit_status = False
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.runner, "run")
    monkeypatch.setattr(w.svc.vcs, "unfinished_statuses", raises(AssertionError("read")), raising=False)
    w.restart()
    assert w.rows == ["error"] and not w.posted


# ---- the code host is away in between -----------------------------------------------------------------

def unread(w, monkeypatch):
    """ferry starts again, but can't read the change yet: what was cut off stays open."""
    with monkeypatch.context() as m:
        m.setattr(w.svc.vcs, "list_notes", raises(ConnectionError("down")))
        w.restart()
    w.svc._inventories = ("homelab",)


def away(w, monkeypatch):
    """The next job runs, and the code host takes no status from then on."""
    with monkeypatch.context() as m:
        real = w.runner.run
        m.setattr(w.runner, "run", lambda req: (w.host.down.update(POST=502), real(req))[1])
        return w.one()


def of(w, name, ack):
    """The status leads to the job whose first comment had the link `ack`: to its record, if it has one."""
    if w.svc.audit is None:
        return w.host.held[name]["target_url"] is None
    runs = [i["run"] for i in w.svc.live.job(ack).state["invs"] if i["run"]]
    return w.host.held[name]["target_url"] in [f"{BASE}/runs/{r}" for r in runs] + [f"{BASE}/runs/job/{ack}"]


def ack(w):
    return w.link() if w.svc.audit else None


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_a_newer_job_that_finished_is_never_written_over(cut, monkeypatch, action):
    """The older job left no result. The newer one's is signed, but the code host was away for its status."""
    w = cut()
    if action == "apply":
        w.planned()
    w.say(f"/ferry {action}")
    if action == "plan":  # the apply only waited
        w.killed_at(monkeypatch, w.runner, "run")
    unread(w, monkeypatch)
    w.say(f"/ferry {action}")
    newer, name = ack(w), f"ferry/{action}: homelab"
    assert away(w, monkeypatch)["ok"]
    assert w.host.says(name)[1] == "running" and w.rows[-2:] == ["running" if action == "plan" else "queued", "ok"]
    w.svc.recover_acks()  # still away: nothing is lost
    assert w.rows[-2] in ("running", "queued")
    w.restart()
    bodies, n = w.bodies(), len(w.posted)
    w.host.down.clear()
    w.svc.recover_acks()
    # It ends as the newer job did, and leads there.
    assert w.host.says(name) == ("success", "plan is clean" if action == "plan" else f"applied by {w.first}")
    assert of(w, name, newer) and w.rows[-2:] == ["error", "ok"] and w.bodies() == bodies
    assert not [p for p in w.posted[n:] if "ferry " in p["description"]]
    if action == "plan":
        assert w.host.says(APPLY) == PLANNED and of(w, APPLY, newer)
    n = len(w.posted)
    w.restart()
    assert len(w.posted) == n


def test_a_newer_job_that_finished_without_a_result_ends_the_status(cut, monkeypatch):
    """It was refused, and says so in its comment. The status is still the older job's or its own "queued"."""
    w = cut()
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.runner, "run")
    unread(w, monkeypatch)
    w.say("/ferry plan")
    newer = ack(w)
    w.host.down["POST"] = 502
    with monkeypatch.context() as m:
        policy(w, m)
        assert not w.one()["ok"]
    w.host.down.clear()
    w.svc.recover_acks()
    assert w.host.says(PLAN) == ("failed" if w.gitlab else "failure", "plan refused") and of(w, PLAN, newer)
    assert w.rows == ["error", "refused"]


def test_a_job_that_waited_leaves_the_status_of_one_that_finished(cut, monkeypatch):
    """The one that finished couldn't post its status. The one after it never ran, and says nothing of it."""
    w = cut()
    w.svc._inventories = ("homelab",)
    w.say("/ferry plan")
    first = ack(w)
    w.say("/ferry plan --limit ntp-1")
    assert away(w, monkeypatch)["ok"]
    w.host.down.clear()
    if not w.gitlab:
        assert w.host.says(PLAN)[1] == "running"
    w.restart()
    assert w.host.says(PLAN) == ("success", "plan is clean") and of(w, PLAN, first)
    assert w.rows == ["ok", "error"]


def test_a_result_keeps_its_status_when_the_change_moved_on(cut, monkeypatch):
    """A newer job of the change, but not of this status: an apply after the plan. The plan's own word is said."""
    w = cut()
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.svc, "_plan_status")
    unread(w, monkeypatch)
    w.approve()
    w.say("/ferry apply")
    assert w.one()["ok"]
    applied = dict(w.host.held[APPLY])
    assert w.host.says(PLAN)[1] == "running"
    w.svc.recover_acks()
    assert w.host.says(PLAN) == ("success", "plan is clean") and w.host.held[APPLY] == applied
    assert w.rows == ["ok", "ok"]


@pytest.mark.parametrize("restart", [False, True], ids=["", "and_again"])
@pytest.mark.parametrize("status,again", [(502, True), (429, True), (403, False), (422, False)])
def test_the_status_of_a_result_is_tried_until_it_is_written(cut, monkeypatch, status, again, restart):
    w = cut()
    w.say("/ferry plan")
    pid = ack(w)
    w.killed_at(monkeypatch, w.svc, "_plan_status")
    w.host.down["POST"] = status
    bodies, calls = w.bodies(), w.comment_calls()
    w.restart()
    assert w.host.says(PLAN)[1] == "running" and w.rows == ["running" if again else "ok"]
    w.svc.recover_acks()
    w.host.down.clear()
    w.restart() if restart else w.svc.recover_acks()
    assert w.rows == ["ok"] and w.bodies() == bodies and w.comment_calls() == calls
    if again:
        assert w.host.says(PLAN) == ("success", "plan is clean") and w.host.says(APPLY) == PLANNED and of(w, PLAN, pid)
    n = len(w.posted)
    w.svc.recover_acks()
    w.restart()
    assert len(w.posted) == n


@pytest.mark.parametrize("restart", [False, True], ids=["", "and_again"])
def test_inventories_that_didnt_run_are_tried_again_too(cut, monkeypatch, restart):
    w = cut(two=True, runs=[clean_run(), clean_run(), failed_run()])
    w.planned()
    w.svc._inventories = ("homelab", "prod")
    w.say("/ferry apply")
    pid = ack(w)
    w.killed_at(monkeypatch, w.svc, "_apply_status")
    real = w.svc.vcs.set_status

    def only_homelab(sha, name, *a):
        if "prod" in name:
            raise ConnectionError("down")
        real(sha, name, *a)
    n = len(w.posted)
    with monkeypatch.context() as m:
        m.setattr(w.svc.vcs, "set_status", only_homelab)
        w.restart()
        failed = ("failed" if w.gitlab else "failure", "apply had failures")
        assert w.host.says(APPLY) == failed and w.rows == ["ok", "running"]
        bodies, calls = w.bodies(), w.comment_calls()
        assert "`prod` not run" in bodies[-1].splitlines()[0]
        w.svc.recover_acks()
        assert len(w.posted) == n + 1  # what was written isn't written again every minute
    w.restart() if restart else w.svc.recover_acks()
    assert w.host.says("ferry/apply: prod") == ("canceled" if w.gitlab else "failure",
                                                "not run: `homelab` didn't apply cleanly")
    assert w.host.says(APPLY) == failed and of(w, "ferry/apply: prod", pid)
    assert w.rows == ["ok", "failed"] and w.bodies() == bodies and w.comment_calls() == calls


def test_a_github_rate_limit_is_no_refusal(repo, tmp_path, monkeypatch):
    """GitHub answers 403 to it, as it does without the permission. Statuses stay on."""
    w = Restartable("github", repo, tmp_path)
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.svc, "_plan_status")
    with monkeypatch.context() as m:
        m.setattr(w.svc.vcs, "set_status", raises(GitHubError(
            403, "POST", "/statuses", '{"message": "You have exceeded a secondary rate limit."}')))
        w.restart()
    assert w.rows == ["running"]
    w.svc.recover_acks()
    assert w.rows == ["ok"] and w.host.says(PLAN) == ("success", "plan is clean")


@pytest.mark.parametrize("ran", [False, True])
def test_a_stop_that_couldnt_post_the_status_leaves_it_to_the_next_start(cut, monkeypatch, ran):
    """The waiting job's comment took the news; the code host didn't take its status."""
    w = cut()
    w.svc._inventories = ("homelab",)
    w.say("/ferry plan")
    if ran:  # one runs, one waits
        w.say("/ferry plan --limit ntp-1")
        w.svc._active = w.svc.jobs.get_nowait()
        w.svc._start_ack(w.svc._active)
    w.host.down["POST"] = 502
    w.svc.tell_waiting()
    assert "ferry is stopping" in w.said[-1]["body"] and w.rows[-1] == "queued"
    w.host.down.clear()
    said = w.said[-1]["body"]
    w.restart()
    assert w.said[-1]["body"] == said and set(w.rows) == {"error"}
    assert w.host.says(PLAN) == (CUT[w.gitlab]["plan"] if ran else queued(w.gitlab))


@pytest.mark.parametrize("status,again", [(502, True), (404, False)])
def test_a_first_comment_that_still_says_running_is_tried_again(cut, monkeypatch, status, again):
    """The result is in a comment of its own. "Done" on the first one can't be written yet."""
    w = cut()
    w.say("/ferry plan")
    monkeypatch.setitem(w.svc._fence, 1, 99)  # as after a comment newer than the first one
    w.killed_at(monkeypatch, w.svc, "_close_ack")
    first = next(c for c in w.said if render.ack_state(c["body"]) == "running")
    error = type("Down", (Exception,), {"status": status})
    with monkeypatch.context() as m:
        m.setattr(w.svc.vcs, "edit_note", raises(error()))
        w.restart()
    assert render.ack_state(first["body"]) == "running" and w.rows == ["running" if again else "ok"]
    n = len(w.said)
    w.svc.recover_acks()
    assert render.ack_state(first["body"]) == ("done" if again else "running")
    assert w.rows == ["ok"] and len(w.said) == n


@pytest.mark.parametrize("comes", [False, True])
def test_a_job_that_comes_in_while_a_status_is_ended_keeps_its_own(cut, monkeypatch, comes):
    """After the look at the jobs that finished, before the write."""
    w = cut()
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.runner, "run")
    unread(w, monkeypatch)
    look, n = w.svc._finished_after, len(w.posted)

    def then(*a):
        found = look(*a)
        if comes:
            w.say("/ferry plan")
        return found
    monkeypatch.setattr(w.svc, "_finished_after", then)
    w.svc.recover_acks()
    if comes:
        assert [p["description"] for p in w.posted[n:]] == ([] if w.gitlab else ["queued"])
        assert w.one()["ok"] and w.host.says(PLAN) == ("success", "plan is clean")
    else:
        assert w.host.says(PLAN) == CUT[w.gitlab]["plan"]


def test_a_newer_job_counts_when_its_row_has_left_the_history(cut, monkeypatch):
    w = cut()
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.runner, "run")
    unread(w, monkeypatch)
    w.say("/ferry plan")
    newer = ack(w)
    assert away(w, monkeypatch)["ok"]
    w.host.down.clear()
    w.svc.state.job_history = 1
    w.svc.state.record_job({"action": "drift", "result": "ok"})
    assert [r["action"] for r in w.svc.state.jobs()] == ["drift"]
    w.svc.recover_acks()
    assert w.host.says(PLAN) == ("success", "plan is clean") and of(w, PLAN, newer)


def test_an_apply_that_an_older_version_left_running_never_turns_green(cut, monkeypatch):
    """0.19.0 closed the row of a job that was cut off, and not its status. A later job only waited."""
    w = cut()
    w.planned()
    w.svc._inventories = ("homelab",)
    w.say("/ferry apply")
    assert w.one()["ok"]
    w.say("/ferry apply")
    w.killed_at(monkeypatch, w.svc, "_plan_or_apply")
    w.svc.state.update_job(3, {"result": "error"})
    w.say("/ferry apply")
    n = len(w.posted)
    w.restart()
    assert "success" not in [p["state"] for p in w.posted[n:]]
    assert w.host.says(APPLY) == (CUT[True]["apply"] if w.gitlab else queued(False))


@pytest.mark.parametrize("readable", [True, False])
def test_a_newer_job_of_another_change_on_the_same_commit_counts(cut, monkeypatch, readable):
    """Its result is in the other change's comments: they are read too, or it is asked again later."""
    w = cut()
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.runner, "run")
    unread(w, monkeypatch)
    w.say("/ferry plan")
    assert away(w, monkeypatch)["ok"]
    w.host.down.clear()
    result = w.said.pop()  # as if the second plan had been the other change's
    w.svc.state.update_job(2, {"pr": 2})
    real = w.svc.vcs.list_notes
    bot = w.svc.vcs.bot_username()
    monkeypatch.setattr(w.svc.vcs, "list_notes", lambda pr: real(pr) if pr == 1 else [
        Note(id=result["id"], author=bot, body=result["body"], created_at="")] if readable else raises(OSError("down"))())
    w.svc.recover_acks()
    if readable:
        assert w.host.says(PLAN) == ("success", "plan is clean") and w.rows == ["error", "ok"]
    else:
        assert w.host.says(PLAN)[1] == "running" and w.rows == ["running", "ok"]


def test_a_newer_plan_that_changed_nothing_passes_the_apply(repo, tmp_path, monkeypatch, kind):
    """apply.auto_pass_unchanged, as at the plan's normal end."""
    (repo / "ferry.yaml").write_text((repo / "ferry.yaml").read_text() + "  auto_pass_unchanged: true\n")
    w = Restartable(kind, repo, tmp_path, runs=[([ev_stats(**{"ntp-1": stats(ok=5)})], 0)])
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.runner, "run")
    unread(w, monkeypatch)
    w.say("/ferry plan")
    assert away(w, monkeypatch)["ok"]
    w.host.down.clear()
    w.svc.recover_acks()
    assert w.host.says(PLAN) == ("success", "plan is clean") and w.host.says(APPLY) == ("success", AUTO_PASS)


@pytest.mark.parametrize("page", [True, False], ids=["has_a_page", "has_none"])
@pytest.mark.parametrize("result", ["signed", "refused"])
def test_a_page_from_before_the_state_file_was_lost_is_never_linked(watched, monkeypatch, tmp_path, result, page):  # noqa: F811
    """The job numbers began again, and the pages of the old ones are still there."""
    w = watched()
    for _ in range(2):
        w.planned()
    old = {w.link(-1), w.link(-2)} if "/runs/job/" in w.said[-1]["body"] else {
        p for n in (1, 2) for p, _ in w.svc.audit.store.live_jobs_of(n)}
    old |= {w.svc.live.job(p).state["invs"][0]["run"] for p in old}
    assert len(old) == 4
    w.db = tmp_path / "new.db"
    w.svc.state = SQLiteState(w.db)
    later = w.svc.clock() + 100
    w.svc.clock = lambda: later
    w.svc.state.saw_head(1, w.w.sha, later - 120)
    w.say("/ferry plan")
    w.killed_at(monkeypatch, w.runner, "run")
    unread(w, monkeypatch)
    with monkeypatch.context() as m:
        if not page:
            m.setattr(type(w.svc.live), "open_job", raises(OSError("disk full")))
        w.say("/ferry plan")
        newer = w.link() if page else None
        if result == "signed":
            assert away(w, m)["ok"]
        else:
            policy(w, m)
            w.host.down["POST"] = 502
            assert not w.one()["ok"]
    assert w.rows == ["running", "ok" if result == "signed" else "refused"]
    w.host.down.clear()
    w.svc.recover_acks()
    assert w.host.says(PLAN)[1] == ("plan is clean" if result == "signed" else "plan refused")
    url = w.host.held[PLAN]["target_url"]
    assert of(w, PLAN, newer) if page else url is None
    assert not url or url.rsplit("/", 1)[1] not in old
