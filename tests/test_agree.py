"""A change's comment, its commit statuses and its job's page lead to each other and say the same: every reason
why nothing ran carries the link (#211), a status that a restart cut off ends (#202), and what GitLab makes of
an apply that waits (#212). Everything runs against both code hosts."""

import logging
from dataclasses import replace

import pytest
from test_job_page import BASE, JOB_LINK, Watched, watched  # noqa: F401 (a fixture)
from test_restart import CUT, Killed, Restartable, disk_full
from test_service import NOW, clean_run, failed_run

from ferry import render
from ferry.engine import Engine
from ferry.locks import new_lock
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
