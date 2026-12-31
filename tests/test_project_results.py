"""`refused` or `failed`, for a job with named playbooks (#250): did a gate stop it, or did Ansible run?"""
import pytest

from fakes import stats, ev_result, ev_stats
from test_plan_playbook import affected_both, repo  # noqa: F401
from test_restart import Restartable, kind  # noqa: F401
from test_service import failed_run

from ferry.engine import Engine, Outcome
from ferry.locks import Lock
from ferry.service import Job, Service, job_result


def reaches(host, changed=1):
    events = [ev_result(host, "Write a file", "changed")] if changed else []
    return [*events, ev_stats(**{host: stats(ok=1, changed=changed)})], 0


CUT_OFF = ([], -9)  # killed before it reported a single host


@pytest.fixture
def side(kind, repo, tmp_path):  # noqa: F811
    """Two projects on one inventory; `site` reaches ntp-1, `users` reaches login-1."""
    side = Restartable(kind, repo, tmp_path, runs=[reaches("ntp-1"), reaches("login-1")])
    affected_both(side)
    return side


def end_of(side, command):
    """The job as /jobs and the metrics have it, and how many playbooks it started."""
    before = len(side.runner.requests)
    side.say(command)
    out = side.one()
    row = side.svc.state.jobs()[0]
    assert (row["result"], row["cause"]) == (out["result"], out["cause"])
    return out["result"], out["cause"], len(side.runner.requests) - before


# ---- a gate said no: nothing ran ------------------------------------------------------------------

@pytest.mark.parametrize("command", ["/ferry apply", "/ferry apply -p users"])
def test_an_apply_on_a_blocked_inventory_is_refused(side, command):
    side.planned()
    side.runner.queue = [CUT_OFF]
    end_of(side, "/ferry apply -p site")
    assert end_of(side, command) == ("refused", "inventory_blocked", 0)


@pytest.mark.parametrize("command", ["/ferry apply", "/ferry apply -p users"])
def test_an_apply_without_approval_is_refused(side, command):
    side.say("/ferry plan")
    assert side.one()["ok"]
    assert end_of(side, command) == ("refused", "approval_missing", 0)


@pytest.mark.parametrize("command", ["/ferry plan", "/ferry plan -p users"])
def test_a_plan_on_a_locked_inventory_is_refused(side, command):
    side.svc.locks.try_acquire(Lock("homelab", "run:1", side.w.sha, "operator", side.svc.clock()))
    assert end_of(side, command) == ("refused", "inventory_locked", 0)


def test_a_project_that_is_not_there_is_refused(side):
    assert end_of(side, "/ferry plan -p nope") == ("refused", "bad_request", 0)


# ---- Ansible ran: whatever its siblings say, that isn't "refused" -----------------------------------

@pytest.mark.parametrize("run, cause", [(failed_run(), "playbook_failed"), (CUT_OFF, "cut_off")])
def test_an_apply_that_stops_at_the_first_project_failed(side, run, cause):
    side.planned()
    side.runner.queue = [run]
    assert end_of(side, "/ferry apply") == ("failed", cause, 1)  # `users` says "not run after earlier failure"


def test_an_apply_that_fails_after_a_project_without_changes_failed(side):
    side.runner.queue = [reaches("ntp-1", changed=0), reaches("login-1")]
    side.planned()
    side.runner.queue = [failed_run()]
    assert end_of(side, "/ferry apply") == ("failed", "playbook_failed", 1)  # `site` says "nothing to apply"


def test_a_plan_with_one_failed_project_failed(side):
    side.runner.queue = [failed_run(), reaches("login-1")]
    assert end_of(side, "/ferry plan") == ("failed", "playbook_failed", 2)


@pytest.mark.parametrize("projects", [True, False])
def test_a_failed_run_with_a_reason_is_still_failed(kind, repo, tmp_path, monkeypatch, projects):  # noqa: F811
    if not projects:  # one playbook, as in a ferry.yaml without `playbooks`
        config = repo / "ferry.yaml"
        config.write_text("".join(config.read_text().splitlines(keepends=True)[3:]))
        assert "playbooks" not in config.read_text()
    side = Restartable(kind, repo, tmp_path, runs=[reaches("ntp-1"), reaches("login-1")][:2 if projects else 1])
    if projects:
        affected_both(side)
    side.planned()
    real = Engine.apply

    def apply(self, *args, **kw):
        out = real(self, *args, **kw)
        out.reasons = ["something to say about this run"]
        return out
    monkeypatch.setattr(Engine, "apply", apply)
    side.runner.queue = [failed_run()]
    assert end_of(side, "/ferry apply")[::2] == ("failed", 1)


# ---- the same after a restart, from the posted results ----------------------------------------------

def test_a_restart_finds_a_refused_project(side, monkeypatch):
    real = Engine.plan

    def plan(self, *args, playbook=None, **kw):
        if playbook == "users":
            return Outcome(False, "plan", ["a gate said no"])
        return real(self, *args, playbook=playbook, **kw)
    monkeypatch.setattr(Engine, "plan", plan)
    side.say("/ferry plan")
    side.killed_before_the_row_closes(monkeypatch)
    side.restart()
    assert side.rows[-1] == "refused"


GOOD, REFUSED, FAILED = {"ok": True, "reasons": []}, {"ok": False, "reasons": ["no"]}, {"ok": False, "reasons": []}


@pytest.mark.parametrize("action, before, last, end", [
    ("plan", GOOD, GOOD, "ok"),
    ("plan", GOOD, REFUSED, "refused"),
    ("plan", REFUSED, GOOD, "refused"),
    ("plan", GOOD, FAILED, "failed"),
    ("plan", FAILED, GOOD, "failed"),
    ("plan", FAILED, REFUSED, "failed"),
    ("apply", {**GOOD, "unsaved": True}, GOOD, "error"),
])
def test_the_last_result_says_the_same_as_the_job(action, before, last, end):
    pairs = [("homelab", "site"), ("homelab", "users")]
    batch = {"projects": [], "completed_projects": []}
    stamp = Service._project_stamp(Job(action, 1, id=7), *pairs[1], pairs, {pairs[0]: before}, batch)
    assert stamp("homelab", last["ok"], last["reasons"])["end"] == end
    assert job_result({"ok": before["ok"] and last["ok"], "inventories": {"homelab": {
        **before, "ok": before["ok"] and last["ok"], "playbooks": {"site": before, "users": last}}}}) == end


@pytest.mark.parametrize("last, end", [(REFUSED, "refused"), (FAILED, "failed")])
def test_an_apply_that_stops_early_names_its_end(last, end):
    pairs = [("homelab", "site"), ("homelab", "users")]
    batch = {"projects": [], "completed_projects": []}
    meta = Service._project_stamp(Job("apply", 1, id=7), *pairs[0], pairs, {}, batch)("homelab", False, last["reasons"])
    assert meta["end"] == end
    assert meta["not_run_projects"] == [{"inventory": "homelab", "playbook": "users"}]
