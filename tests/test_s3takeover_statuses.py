"""Takeover status retries must agree with durable outcomes, never overwrite newer work."""
import pytest
from types import SimpleNamespace

from ferry import render
from test_restart import Restartable
from test_service import R
from test_gitlab_service import P


@pytest.fixture(params=["github", "gitlab"])
def side(request, repo, tmp_path):
    return Restartable(request.param, repo, tmp_path, two=True)


def fail_statuses(side, monkeypatch, status=502):
    def refused(*args, **kwargs):
        error = OSError("fixture status outage")
        error.status = status
        raise error
    monkeypatch.setattr(side.svc.vcs, "set_status", refused)


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_takeover_ends_both_inventory_statuses_and_retries_before_closing(side, monkeypatch, action):
    if action == "apply":
        side.planned()
    side.say(f"/ferry {action}")
    side.killed_at(monkeypatch, side.w.runner, "run")
    before = side.bodies()
    side.restart(recover=False)
    # In S3 mode these acknowledgements belong to the former owner and cannot be edited.
    monkeypatch.setattr(side.svc, "_edit_ack", lambda *args: False)
    with monkeypatch.context() as outage:
        fail_statuses(side, outage)
        side.svc.recover_acks()
    assert side.svc.state.unfinished_jobs()
    assert side.svc._unread
    assert side.svc.state.safety_rows("job_recovery")
    side.svc.recover_acks(only=side.svc._unread)
    assert not side.svc.state.unfinished_jobs()
    assert side.bodies()[:len(before)] == before
    for inventory in ("homelab", "prod"):
        assert side.statuses(f"ferry/{action}: {inventory}")[-1][0] not in ("running", "pending", "success")
    assert not side.svc.state.safety_rows("job_recovery")


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_signed_result_status_failure_is_retried_without_duplicate_comments(side, monkeypatch, action):
    if action == "apply":
        side.planned()
    side.say(f"/ferry {action}")
    side.killed_at(monkeypatch, side.svc, f"_{action}_status")
    side.restart(recover=False)
    with monkeypatch.context() as outage:
        fail_statuses(side, outage)
        side.svc.recover_acks()
    assert side.svc.state.unfinished_jobs() and side.svc._unread
    before = side.bodies()
    side.svc.recover_acks(only=side.svc._unread)
    assert not side.svc.state.unfinished_jobs()
    assert side.bodies()[:len(before)] == before
    after = side.bodies()
    side.svc.recover_acks()
    assert side.bodies() == after
    assert side.statuses(f"ferry/{action}: homelab")[-1][0] == "success"


def test_completed_newer_job_prevents_old_missing_result_status_overwrite(side, monkeypatch):
    side.say("/ferry plan")
    side.killed_at(monkeypatch, side.w.runner, "run")
    side.restart(recover=False)
    side.say("/ferry plan")
    assert side.one()["ok"]
    before = len(side.posted)
    side.svc.recover_acks()
    assert len(side.posted) == before
    assert side.statuses("ferry/plan: homelab")[-1][0] == "success"


@pytest.mark.parametrize("newer", [False, True])
def test_late_clean_release_retries_status_and_respects_newer_result(side, monkeypatch, newer):
    side.planned()
    side.say("/ferry apply homelab")
    side.killed_at(monkeypatch, side.w.runner, "run")
    [job] = side.svc.state.unfinished_jobs()
    side.restart()
    [block] = [row for row in side.svc.state.blocks() if row["inventory"] == "homelab"]
    marker = dict(run_id=block["run_id"], job=job["id"], inventory="homelab", sha=side.w.sha,
                  at=side.svc.clock() + 1, ok=True, ended=True, user="fixture", end="ok")
    side.svc.vcs.post_note(1, "Late signed result\n\n" + render.marker("apply", marker, side.svc.marker_key()))
    side.svc.inventory_blocks.reconcile()
    assert not side.svc.state.blocks()
    assert side.svc.state.safety_rows("late_status")
    if newer:
        side.svc.state.record_job(dict(action="apply", pr=1, inventory="homelab", sha=side.w.sha,
                                       result="failed", started=side.svc.clock() + 2))
    with monkeypatch.context() as outage:
        fail_statuses(side, outage)
        side.svc._recover_late_statuses()
    if not newer:
        assert side.svc.state.safety_rows("late_status")
    side.svc._recover_late_statuses()
    assert not side.svc.state.safety_rows("late_status")
    expected = ("failed" if side.gitlab else "failure") if newer else "success"
    assert side.statuses("ferry/apply: homelab")[-1][0] == expected


def test_pruned_newer_status_claim_keeps_its_context(side, monkeypatch):
    side.planned()
    side.say("/ferry apply homelab")
    side.killed_at(monkeypatch, side.w.runner, "run")
    [old] = side.svc.state.unfinished_jobs()
    side.restart()
    side.svc.state.safety_put("status_claim", "retained-claim", dict(
        key="retained-claim", job=old["id"] + 100, pr=1, sha=side.w.sha,
        action="apply", inventory="homelab"))
    marker = dict(sha=side.w.sha, inventory="homelab", ok=True, ended=True, at=side.svc.clock())
    from ferry.service import Job
    before = len(side.posted)
    side.svc._recover_statuses(Job("apply", 1, side.w.sha, "fixture", id=old["id"]), marker, [])
    assert len(side.posted) == before


def test_late_obligation_survives_release_archive_pruning(side,monkeypatch):
    side.planned()
    side.say('/ferry apply homelab')
    side.killed_at(monkeypatch,side.w.runner,'run')
    [job]=side.svc.state.unfinished_jobs()
    side.restart()
    [block]=side.svc.state.blocks()
    marker=dict(run_id=block['run_id'],job=job['id'],inventory='homelab',sha=side.w.sha,at=side.svc.clock()+1,ok=True,ended=True,user='fixture',end='ok')
    side.svc.vcs.post_note(1,render.marker('apply',marker,side.svc.marker_key()))
    side.svc.inventory_blocks.reconcile()
    assert side.svc.state.safety_rows('late_status')
    # Model a long status outage while 200 subsequent releases archive successfully.
    original=side.svc.state.block_audit()[0]
    side.svc.state.safety_put('release',original['release_id'],{**original,'audit_saved':True})
    for n in range(201):
        side.svc.state.safety_put('release',f'new-{n}',dict(run_id=f'new-{n}',release_id=f'new-{n}',at=side.svc.clock()+n+2,audit_saved=True))
    monkeypatch.setattr(side.svc.inventory_blocks,'_followup_saved',lambda *a:True)
    side.svc.audit=SimpleNamespace(store=SimpleNamespace())
    side.svc.inventory_blocks.maintain()
    assert any(r['run_id']==block['run_id'] for r in side.svc.state.block_audit())
    before=len(side.posted)
    side.svc._recover_late_statuses()
    assert any(p['state']=='success' for p in side.posted[before:]), (side.posted[before:],side.svc.state.safety_rows('late_status'))



def test_overlapping_status_publishers_keep_newest_generation(side, monkeypatch):
    import threading
    from ferry.service import Job
    state = side.svc.state
    older = state.open_job(dict(action="plan", pr=1, sha=side.w.sha, inventory="homelab", started=1))
    newer = state.open_job(dict(action="plan", pr=1, sha=side.w.sha, inventory="homelab", started=2))
    entered, resume, attempted, completed = (threading.Event() for _ in range(4))
    original = state.safety_rows
    def rows(kind):
        result = original(kind)
        if kind == "status_claim" and threading.current_thread().name == "old-status":
            entered.set()
            assert resume.wait(5)
        return result
    monkeypatch.setattr(state, "safety_rows", rows)
    errors = []
    def publish(identifier, name):
        try:
            if identifier == newer:
                attempted.set()
            side.svc._post_status(side.w.sha, "plan", "homelab", "pending", name,
                                 Job("plan", 1, side.w.sha, "fixture", id=identifier))
            if identifier == newer:
                completed.set()
        except BaseException as error:
            errors.append(error)
    old = threading.Thread(target=publish, args=(older, "old queued"), name="old-status")
    new = threading.Thread(target=publish, args=(newer, "new queued"))
    old.start()
    try:
        assert entered.wait(5)
        new.start()
        assert attempted.wait(5)
        assert not completed.wait(.05)
    finally:
        resume.set()
        old.join(5)
        if new.ident is not None:
            new.join(5)
    assert not old.is_alive() and not new.is_alive() and not errors
    [claim] = original("status_claim")
    assert claim["job"] == newer
    assert side.statuses("ferry/plan: homelab")[-1][1] == "new queued"


def test_first_successor_cutoff_comment_names_block_command_and_host_risk(side, monkeypatch):
    side.planned()
    side.say("/ferry apply homelab")
    side.killed_at(monkeypatch, side.w.runner, "run")
    before = side.bodies()
    side.restart(recover=False)
    monkeypatch.setattr(side.svc, "_edit_ack", lambda *args: False)
    side.svc.recover_acks()
    [block] = side.svc.state.blocks()
    first = side.bodies()[len(before)]
    assert f"block {render.inline(block['code'])}" in first
    assert f"/ferry release homelab {block['code']} REASON" in first
    assert "Tasks may still be running on hosts" in first
