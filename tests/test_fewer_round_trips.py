"""Fewer human round trips on GitLab, each behind its own ferry.yaml switch (all off by default):

- apply.auto_pass_unchanged: a clean plan of the head that changes nothing passes `ferry/apply` itself.
- apply.auto_rebase: an MR behind its base is rebased with GitLab's rebase API instead of refused.
- apply.keep_approval_on_same_diff: an approval survives a rebase that leaves the MR's diff unchanged.

The invariant they keep: anything that changes a host was approved on that exact diff.
"""

import pytest
from fakes import ev_result, ev_stats, stats
from test_gitlab import API, FakeGitLab
from test_gitlab_service import BOT, MR, P, World, apply_reasons
from test_service import clean_run, git

from ferry.engine import nothing_to_apply, unchanged
from ferry.service import AUTO_PASS
from ferry.vcs.gitlab import GitLabBackend, GitLabClient

APPROVED = "2026-11-20T12:05:00Z"  # after the World's head arrived (12:00)


def unchanged_run(hosts=("ntp-1",)):
    evs = [ev_result(h, "Write chrony.conf", "ok", role="chrony") for h in hosts]
    return (evs + [ev_stats(**{h: stats(ok=5) for h in hosts})], 0)


def unreachable_run():
    return ([ev_result("ntp-1", "Gathering Facts", "unreachable"),
             ev_stats(**{"ntp-1": stats(ok=0, unreachable=1)})], 4)


def make_world(repo, tmp_path, runs, **switches):
    if switches:
        text = (repo / "ferry.yaml").read_text()
        (repo / "ferry.yaml").write_text(text + "".join(f"  {k}: {str(v).lower()}\n" for k, v in switches.items()))
    w = World(repo, tmp_path / "world", runs=runs)
    w.posted = []
    w.svc.settings.commit_status = True
    w.gl.routes[("POST", f"{P}/statuses/{w.sha}")] = lambda u, d: (w.posted.append(d) or 201, d)
    return w


def apply_statuses(w, sha=None):
    return [(p["state"], p.get("description")) for p in w.posted if p["name"] == "ferry/apply: homelab"]


def plan(w):
    w.deliver("Merge Request Hook", w.mr_event())
    return w.drain()


# ---- A: apply.auto_pass_unchanged ----------------------------------------------------------------

def test_an_unchanged_clean_plan_auto_passes_the_apply_status(repo, tmp_path):
    w = make_world(repo, tmp_path, (unchanged_run(),), auto_pass_unchanged=True)
    [r] = plan(w)
    assert r["ok"], r
    assert apply_statuses(w)[-1] == ("success", AUTO_PASS)
    assert AUTO_PASS == "no changes, nothing to apply (auto)"


def test_a_plan_with_changes_still_waits_for_an_apply(repo, tmp_path):
    w = make_world(repo, tmp_path, (clean_run(),), auto_pass_unchanged=True)
    [r] = plan(w)
    assert r["ok"], r
    assert apply_statuses(w)[-1] == ("pending", "planned; not applied yet")


def test_an_unreachable_host_is_never_auto_passed(repo, tmp_path):
    w = make_world(repo, tmp_path, (unreachable_run(),), auto_pass_unchanged=True)
    [r] = plan(w)
    assert not r["ok"]
    assert all(state != "success" for state, _ in apply_statuses(w))


def test_a_failed_plan_is_never_auto_passed(repo, tmp_path):
    failed = ([ev_result("ntp-1", "Write chrony.conf", "failed", role="chrony", msg="boom"),
               ev_stats(**{"ntp-1": stats(ok=2, failures=1)})], 2)
    w = make_world(repo, tmp_path, (failed,), auto_pass_unchanged=True)
    [r] = plan(w)
    assert not r["ok"]
    assert all(state != "success" for state, _ in apply_statuses(w))


def test_a_plan_of_a_head_that_moved_on_is_not_auto_passed(repo, tmp_path):
    w = make_world(repo, tmp_path, (unchanged_run(),), auto_pass_unchanged=True)
    run = w.runner.run

    def push_during_the_plan(req):
        out = run(req)
        w.sha_now = "f" * 40  # someone pushed while the plan ran
        return out
    w.runner.run = push_during_the_plan
    real = w.mr_json
    w.mr_json = lambda: {**real(), "sha": getattr(w, "sha_now", w.sha)}
    plan(w)
    assert apply_statuses(w)[-1] == ("pending", "planned; not applied yet")


def test_auto_pass_is_off_by_default(repo, tmp_path):
    w = make_world(repo, tmp_path, (unchanged_run(),))
    plan(w)
    assert apply_statuses(w)[-1] == ("pending", "planned; not applied yet")


def test_a_plan_behind_main_is_not_auto_passed(repo, tmp_path):
    w = make_world(repo, tmp_path, (unchanged_run(),), auto_pass_unchanged=True)
    w.behind = 2
    plan(w)
    assert apply_statuses(w)[-1] == ("pending", "planned; not applied yet")


def test_a_bare_apply_skips_an_auto_passed_inventory_and_a_named_one_is_checked_as_ever(repo, tmp_path):
    w = make_world(repo, tmp_path, (unchanged_run(),), auto_pass_unchanged=True)
    plan(w)
    n = len(w.runner.requests)
    r, reasons = apply_reasons(w, "bare")  # no approval: but nothing to apply, so nothing is checked
    assert r["ok"] and reasons == ["nothing to apply: its plan changed nothing"]
    assert len(w.runner.requests) == n  # nothing ran
    w.deliver("Note Hook", w.note_event("/ferry apply homelab"))
    [r] = w.drain()
    assert not r["ok"] and any("approval" in x for x in r["inventories"]["homelab"]["reasons"])
    assert len(w.runner.requests) == n


@pytest.mark.parametrize("extra", [{"user_limit": "ntp-1", "run_limit": "ntp-1"}, {"tags": "chrony"},
                                   {"skip_tags": "x"}, {"behind": 1}, {"behind": None}])
def test_a_narrowed_or_behind_plan_is_not_unchanged(extra):
    base = {"sha": "a" * 40, "config": "c", "clean": True, "noop": False,
            "counts": {"hosts": 3, "changed_tasks": 0, "failed_tasks": 0}}
    assert unchanged(base) and nothing_to_apply(base, "a" * 40, "c", True)
    assert not nothing_to_apply(base, "a" * 40, "c", False)
    assert not unchanged({**base, **extra})


@pytest.mark.parametrize("counts", [{"hosts": 0, "changed_tasks": 0, "failed_tasks": 0},
                                    {"hosts": 2, "changed_tasks": 1, "failed_tasks": 0},
                                    {"hosts": 2, "changed_tasks": 0, "failed_tasks": 1},
                                    {"hosts": 2}, None])
def test_only_a_run_that_reached_hosts_and_changed_nothing_is_unchanged(counts):
    plan_ = {"sha": "a" * 40, "config": "c", "clean": True, "counts": counts}
    assert not unchanged(plan_)
    assert not unchanged({"sha": "a" * 40, "config": "c", "clean": False,
                          "counts": {"hosts": 2, "changed_tasks": 0, "failed_tasks": 0}})


def test_a_stale_plan_is_not_skipped():
    p = {"sha": "a" * 40, "config": "c", "clean": True,
         "counts": {"hosts": 2, "changed_tasks": 0, "failed_tasks": 0}}
    assert not nothing_to_apply(p, "b" * 40, "c", True)  # older than the head
    assert not nothing_to_apply(p, "a" * 40, "other", True)  # another ferry.yaml


# ---- B: apply.auto_rebase ------------------------------------------------------------------------

def fake_rebase(w, repo, tmp_path, conflict=False):
    """GitLab's rebase API: PUT .../rebase, then the MR reports rebase_in_progress until it's done."""
    w.rebase_calls, w.extra_mr = [], {}
    bare = tmp_path / "world" / "remote.git"

    def put(u, d):
        w.rebase_calls.append(w.sha)
        if conflict:
            w.extra_mr = {"merge_error": "Rebase failed: Rebase locally, resolve all conflicts, then push the branch."}
            return 202, {"rebase_in_progress": True}
        git(repo, "commit", "--amend", "-qm", "mr (rebased)")
        new = git(repo, "rev-parse", "HEAD")
        git(bare, "fetch", "-q", str(repo), f"+{new}:refs/merge-requests/1/head")
        w.old_sha, w.sha, w.behind = w.sha, new, 0
        w.gl.routes[("POST", f"{P}/statuses/{new}")] = lambda u, d: (w.posted.append(d) or 201, d)
        return 202, {"rebase_in_progress": True}
    w.gl.routes[("PUT", f"{MR}/rebase")] = put
    real = w.mr_json
    w.mr_json = lambda: {**real(), **w.extra_mr, "rebase_in_progress": False}


def writes(w):
    return [(m, u[len(API):].split("?")[0]) for m, u, _ in w.gl.calls
            if m != "GET" and "/notes" not in u and "/statuses/" not in u]


def test_an_apply_behind_main_rebases_and_the_new_head_is_planned(repo, tmp_path):
    w = make_world(repo, tmp_path, (clean_run(), clean_run()), auto_rebase=True)
    plan(w)
    old = w.sha
    w.behind = 2
    w.approved_by = [{"user": {"username": "alice"}, "approved_at": APPROVED}]
    fake_rebase(w, repo, tmp_path)
    r, reasons = apply_reasons(w, "rb-1")
    assert not r["ok"] and r["rebased"] == w.sha[:12] and w.sha != old
    assert w.rebase_calls == [old]
    assert writes(w) == [("PUT", f"{MR}/rebase")]  # GitLab's rebase; no push, no force-push from ferry
    body = w.notes[-1]["body"]
    assert "rebased onto `main`" in body and "2 commit(s) behind" in body and "apply again" in body
    assert sum("rebased onto `main`" in n["body"] for n in w.notes) == 1
    assert len(w.runner.requests) == 1  # nothing ran: no plan of the stale branch, no apply
    # GitLab's push event for the rebased head plans it (whoever pushed: here ferry's own account)
    users = w.gl.routes[("GET", "/users")]  # ferry's own account is a Developer, as in production
    w.gl.routes[("GET", "/users")] = lambda u, d: (200, [{"id": 9}]) if f"username={BOT}" in u else users(u, d)
    w.gl.routes[("GET", f"{P}/members/all/9")] = {"access_level": 30}
    assert w.deliver("Merge Request Hook", w.mr_event("update", oldrev=old, user=BOT)) == (202, "plan queued")
    [p] = w.drain()
    assert p["ok"] and p["sha"] == w.sha[:12]
    note = [n["body"] for n in w.notes if "ferry:stale-approval" not in n["body"]][-1]
    assert f"`{w.sha[:8]}`" in note and "ferry:plan" in note


def test_a_plan_behind_main_rebases_instead_of_planning_the_stale_branch(repo, tmp_path):
    w = make_world(repo, tmp_path, (clean_run(),), auto_rebase=True)
    w.behind = 1
    fake_rebase(w, repo, tmp_path)
    [r] = plan(w)
    assert r["skipped"] and r["rebased"] == w.sha[:12]
    assert w.runner.requests == []
    assert "rebased onto `main`" in w.notes[-1]["body"] and "plans the new head now" in w.notes[-1]["body"]


def test_a_conflicting_rebase_refuses_the_apply_with_the_usual_reason(repo, tmp_path):
    w = make_world(repo, tmp_path, (clean_run(),), auto_rebase=True)
    plan(w)
    w.behind = 3
    w.approved_by = [{"user": {"username": "alice"}, "approved_at": APPROVED}]
    fake_rebase(w, repo, tmp_path, conflict=True)
    r, reasons = apply_reasons(w, "rb-c")
    assert not r["ok"] and len(w.rebase_calls) == 1
    assert any("3 commit(s) behind `main`: rebase or merge `main`" in x for x in reasons)
    assert len(w.runner.requests) == 1


def test_gitlabs_conflict_flag_skips_the_rebase(repo, tmp_path):
    w = make_world(repo, tmp_path, (clean_run(),), auto_rebase=True)
    plan(w)
    w.behind = 1
    fake_rebase(w, repo, tmp_path)
    w.merge_status = "conflict"
    real = w.mr_json
    w.mr_json = lambda: {**real(), "has_conflicts": True}
    r, reasons = apply_reasons(w, "rb-hc")
    assert not r["ok"] and w.rebase_calls == []


def test_auto_rebase_is_off_by_default(repo, tmp_path):
    w = make_world(repo, tmp_path, (clean_run(),))
    plan(w)
    w.behind = 1
    fake_rebase(w, repo, tmp_path)
    w.approved_by = [{"user": {"username": "alice"}, "approved_at": APPROVED}]
    r, reasons = apply_reasons(w, "rb-off")
    assert not r["ok"] and w.rebase_calls == [] and any("rebase or merge" in x for x in reasons)


def _rebase_backend(states):
    g = FakeGitLab()
    states = iter(states)
    g.routes[("PUT", "/projects/acme%2Fansible/merge_requests/1/rebase")] = {"rebase_in_progress": True}
    g.routes[("GET", "/projects/acme%2Fansible/merge_requests/1")] = lambda u, d: (200, next(states))
    from ferry.vcs.base import ChangeRequest
    cr = ChangeRequest(id=1, head_sha="a" * 40, source_branch="f", target_branch="main", author="bob", state="opened")
    return g, GitLabBackend(GitLabClient(API, "tok", transport=g), "acme/ansible"), cr


def test_the_backend_waits_for_the_head_to_move_not_just_the_flag():
    # live GitLab 18.6 (infra MR, 2026-12-05): rebase_in_progress cleared while `sha` was still the old head
    A, B = "a" * 40, "b" * 40
    g, vcs, cr = _rebase_backend([{"sha": A, "merge_error": None},  # before the PUT
                                  {"sha": A, "rebase_in_progress": True},
                                  {"sha": A, "rebase_in_progress": False},
                                  {"sha": A, "rebase_in_progress": False},
                                  {"sha": B, "rebase_in_progress": False}])
    assert vcs.rebase(cr, sleep=lambda s: None) == B
    assert ("PUT", f"{API}/projects/acme%2Fansible/merge_requests/1/rebase", None) in g.calls


def test_a_new_merge_error_is_a_failed_rebase_and_an_old_one_is_not():
    from ferry.vcs.gitlab import RebaseFailed
    A, B = "a" * 40, "b" * 40
    _, vcs, cr = _rebase_backend([{"sha": A, "merge_error": None},
                                  {"sha": A, "rebase_in_progress": False, "merge_error": "Rebase failed: conflict"}])
    with pytest.raises(RebaseFailed, match="conflict"):
        vcs.rebase(cr, sleep=lambda s: None)
    _, vcs, cr = _rebase_backend([{"sha": A, "merge_error": "old failure"},
                                  {"sha": A, "rebase_in_progress": False, "merge_error": "old failure"},
                                  {"sha": B, "rebase_in_progress": False, "merge_error": "old failure"}])
    assert vcs.rebase(cr, sleep=lambda s: None) == B


def test_no_new_head_in_time_is_a_failed_rebase():
    from ferry.vcs.gitlab import RebaseFailed
    A = "a" * 40
    t = iter(range(0, 1000, 50))
    _, vcs, cr = _rebase_backend([{"sha": A}] + [{"sha": A, "rebase_in_progress": False}] * 50)
    with pytest.raises(RebaseFailed, match="in time"):
        vcs.rebase(cr, sleep=lambda s: None, clock=lambda: next(t))


# ---- C: apply.keep_approval_on_same_diff --------------------------------------------------------

DIFF = "@@ -7,6 +7,7 @@ x\n a: 1\n+b: 2\n c: 3\n"
MOVED = "@@ -9,6 +9,7 @@ x\n a: 1\n+b: 2\n c: 3\n"  # the same change, further down after a rebase


def versions_backend(old_diff=DIFF, new_diff=MOVED, old_pid="p1", new_pid="p1", detail_404=False, **extra):
    g = FakeGitLab()
    p = "/projects/acme%2Fansible/merge_requests/1"
    g.routes[("GET", p)] = {"sha": "b" * 40}
    g.routes[("GET", f"{p}/approvals")] = {"approved_by": [
        {"user": {"username": "james"}, "approved_at": "2026-12-04T23:10:48Z"}]}
    g.routes[("GET", f"{p}/versions")] = [
        {"id": 2, "head_commit_sha": "b" * 40, "created_at": "2026-12-04T23:28:52Z", "state": "collected"},
        {"id": 1, "head_commit_sha": "a" * 40, "created_at": "2026-12-04T23:00:36Z", "state": "collected"}]

    def detail(vid, diff, pid):
        d = {"old_path": "vars.yml", "new_path": "vars.yml", "a_mode": "100644", "b_mode": "100644",
             "new_file": False, "renamed_file": False, "deleted_file": False, "diff": diff,
             "too_large": False, "collapsed": False, **extra}
        return {"id": vid, "state": "collected", "patch_id_sha": pid, "diffs": [d]}
    if not detail_404:
        g.routes[("GET", f"{p}/versions/1")] = detail(1, old_diff, old_pid)
    g.routes[("GET", f"{p}/versions/2")] = detail(2, new_diff, new_pid)
    return GitLabBackend(GitLabClient(API, "tok", transport=g), "acme/ansible")


def test_an_approval_survives_a_rebase_that_leaves_the_diff_alone():
    vcs = versions_backend()
    assert vcs.approvers(1, same_diff=True) == ["james"]
    assert vcs.approvers(1) == []  # off: an approval of another head never counts


@pytest.mark.parametrize("kw", [
    {"new_diff": "@@ -9,6 +9,7 @@ x\n a: 1\n+b: 3\n c: 3\n", "new_pid": "p2"},  # a real change
    {"new_diff": "@@ -9,6 +9,7 @@ x\n a: 1\n+b:  2\n c: 3\n"},  # whitespace only: patch-id agrees, YAML may not
    {"new_pid": "p2"},  # GitLab's patch-id disagrees
    {"new_pid": None},  # no patch-id
    {"too_large": True}, {"collapsed": True},
    {"new_diff": "", "old_diff": ""},  # binary or empty: can't compare
    {"detail_404": True},  # unreadable
])
def test_any_diff_change_or_doubt_needs_a_fresh_approval(kw):
    assert versions_backend(**kw).approvers(1, same_diff=True) == []


def test_the_engine_asks_for_same_diff_approvals_only_when_switched_on(repo, tmp_path):
    w = make_world(repo, tmp_path, (clean_run(), clean_run(), clean_run()), keep_approval_on_same_diff=True)
    plan(w)
    # James approved the previous head (version 1); the head now is a rebase of it (version 2)
    w.gl.routes[("GET", f"{MR}/versions")] = [
        {"id": 2, "head_commit_sha": w.sha, "created_at": "2026-11-20T12:00:00Z", "state": "collected"},
        {"id": 1, "head_commit_sha": "0" * 40, "created_at": "2026-11-20T09:00:00Z", "state": "collected"}]
    for vid, diff in ((1, DIFF), (2, MOVED)):
        w.gl.routes[("GET", f"{MR}/versions/{vid}")] = {"id": vid, "state": "collected", "patch_id_sha": "p1",
                                                         "diffs": [{"old_path": "v", "new_path": "v", "diff": diff}]}
    w.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T10:00:00Z"}]
    r, reasons = apply_reasons(w, "sd-1")
    assert r["ok"], reasons
    # the same approval when the diff changed: refused, as without the switch
    w.gl.routes[("GET", f"{MR}/versions/2")]["diffs"][0]["diff"] = MOVED.replace("b: 2", "b: 9")
    w.gl.routes[("GET", f"{MR}/versions/2")]["patch_id_sha"] = "p9"
    w.deliver("Merge Request Hook", w.mr_event())
    w.drain()
    r, reasons = apply_reasons(w, "sd-2")
    assert not r["ok"] and any("needs 1 approval(s)" in x for x in reasons)
