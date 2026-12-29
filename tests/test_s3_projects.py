"""Named projects in S3 mode: through the real completion path, a saved snapshot and the next owner."""
import pytest

from test_catchup import plan_with_deferred
from test_plan_playbook import affected_both, repo  # noqa: F401
from test_project_blocks import reaches
from test_restart import Killed, Restartable, kind  # noqa: F401
from test_s3serve import owner
from test_s3serve_audit import AuditS3, configure
from test_service import clean_run

from ferry import render


@pytest.fixture
def s3_side(kind, repo, tmp_path):  # noqa: F811
    side = Restartable(kind, repo, tmp_path, runs=[clean_run(), clean_run()])
    affected_both(side)
    side.store = AuditS3()
    side.owners = [configure(side.w, side.store)]
    side.svc.settings.job_timeout_minutes = 1
    yield side
    for persistence in side.owners:
        if not persistence.stop.is_set():
            persistence.release()


def next_owner(side):
    """The first owner is gone; another copy has the saved state and recovers."""
    side.owners[-1].release()
    persistence = owner(side.store)
    side.owners.append(persistence)
    assert persistence.claim()
    old = side.svc
    side.svc = side.w.svc = type(old)(
        settings=old.settings, vcs=old.vcs, locks=persistence.locks, workspace=old.workspace, secret=old.secret,
        runner_factory=old.runner_factory, clock=old.clock, state=persistence.state)
    side.svc.standby = False
    persistence.recovered(side.svc)
    side.svc.inventory_blocks.recover(startup=True)
    side.svc.recover_acks()


@pytest.mark.parametrize("ending", ["clean", "deferred"])
def test_a_project_leaves_nothing_for_catch_up(s3_side, ending):
    s3_side.planned("/ferry plan -p users")
    s3_side.runner.queue = [clean_run() if ending == "clean" else plan_with_deferred()]
    s3_side.say("/ferry apply -p users")
    assert s3_side.one()["ok"]
    next_owner(s3_side)
    assert s3_side.svc.state.defer_rows("homelab") == []
    assert not (s3_side.svc.state.applied_get("homelab") or {}).get("history")


def test_a_finished_project_does_not_finish_its_batch(s3_side, monkeypatch):
    s3_side.planned()
    s3_side.runner.queue = [reaches("ntp-1")]
    run = s3_side.runner.run

    def second_dies(request):
        if request.playbook == "users.yml":
            raise Killed
        return run(request)

    s3_side.say("/ferry apply")
    with monkeypatch.context() as m:
        m.setattr(s3_side.runner, "run", second_dies)
        with pytest.raises(Killed):
            s3_side.one()
    before = s3_side.bodies()
    next_owner(s3_side)
    told = [body for body in s3_side.bodies() if body not in before]
    assert not any("Recovered apply result" in body for body in told)  # `site` posted its own
    markers = [render.trusted_marker(body, s3_side.svc.marker_key()) for body in s3_side.bodies()]
    assert not any(m and m[0] == "apply" and m[1].get("end") == "ok" for m in markers)
    [block] = s3_side.svc.state.blocks()
    assert block["playbook"] == "users"
    assert s3_side.statuses("ferry/apply: homelab")[-1][0] not in ("running", "pending", "success")
    assert not s3_side.svc.state.unfinished_jobs()


def test_a_project_that_ran_but_was_not_told_is_recovered_once(s3_side, monkeypatch):
    s3_side.planned()
    s3_side.runner.queue = [reaches("ntp-1"), reaches("login-1")]
    post = s3_side.svc._post_result

    def dies(job, pr, body):
        marker = render.trusted_marker(body, s3_side.svc.marker_key())
        if marker and marker[0] == "apply" and marker[1].get("playbook") == "users":
            raise Killed
        return post(job, pr, body)

    s3_side.say("/ferry apply")
    with monkeypatch.context() as m:
        m.setattr(s3_side.svc, "_post_result", dies)
        with pytest.raises(Killed):
            s3_side.one()
    requests = list(s3_side.runner.requests)
    next_owner(s3_side)
    assert s3_side.runner.requests == requests and s3_side.svc.state.blocks() == []
    recovered = [m[1] for body in s3_side.bodies() if "Recovered apply result" in body
                 and (m := render.trusted_marker(body, s3_side.svc.marker_key()))]
    assert [(m["playbook"], m["end"]) for m in recovered] == [("users", "ok")]
    assert not s3_side.svc.state.unfinished_jobs()
