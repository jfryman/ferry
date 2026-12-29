"""`cause` in GET /jobs: why a job was refused or failed, from a fixed set and without any text (why.py)."""

import json
import re
import sqlite3
import urllib.error
from contextlib import closing
from pathlib import Path

import pytest
from fakes import ev_stats, stats
from test_github import R, merge_rules
from test_plan_playbook import affected_both
from test_restart import Restartable
from test_runs import api, signer  # noqa: F401 - fixtures
from test_s3serve import initialized, owner
from test_s3state import FakeS3
from test_service import World, clean_run, failed_run, get, http, two_inventory_world, world  # noqa: F401 - fixtures

from ferry.credentials import CredentialError
from ferry.executor import ExecutorError
from ferry.galaxy import GalaxyError
from ferry.service import Job
from ferry.state import JOB_FIELDS, MemoryState, SQLiteState
from ferry.why import CAUSES, KINDS, OTHER, Why, because, cause_of, known, of_job, of_record, ran

CANARY = "canary-host"
LOUD = f"[ERROR]: https://{CANARY}.internal/api answered 503: {CANARY} module output"
FIELDS_0210 = [f for f in JOB_FIELDS if f != "cause"]  # what 0.21.0 reads and writes


def plan(w):
    w.deliver("issue_comment", w.comment_event("/ferry plan"))
    return w.drain()[-1]


def apply(w, approve=True):
    if approve:
        w.reviews.append({"user": {"login": "james"}, "state": "APPROVED", "commit_id": w.sha})
    w.deliver("issue_comment", w.comment_event("/ferry apply"))
    return w.drain()[-1]


def raising(error):
    def broken(*a, **kw):
        raise error
    return broken


# ---- how a job on the worker ends ------------------------------------------------------------------

def unreadable_rules(w, monkeypatch):
    plan(w)
    merge_rules(w.gh, protected=True)
    w.gh.routes[("GET", f"{R}/branches/main/protection")] = lambda q, d: (403, {"message": LOUD})
    apply(w)


def no_approval(w, monkeypatch):
    plan(w)
    apply(w, approve=False)


def no_plan(w, monkeypatch):
    apply(w)


def behind(w, monkeypatch):
    plan(w)
    monkeypatch.setattr(w.svc.vcs, "behind_by", lambda cr: 2)
    apply(w)


def behind_unknown(w, monkeypatch):
    plan(w)
    monkeypatch.setattr(w.svc.vcs, "behind_by", raising(RuntimeError(LOUD)))
    apply(w)


def unclean_plan(w, monkeypatch):
    w.runner.queue = [failed_run()]
    plan(w)
    apply(w)


def policy(w, monkeypatch):
    monkeypatch.setattr("ferry.engine.policy.check", lambda *a: [f"roles/x.yml:1: {LOUD}"])
    plan(w)


def locked(w, monkeypatch):
    from ferry.locks import new_lock
    w.locks.try_acquire(new_lock("homelab", f"run:{CANARY}", w.sha, CANARY))
    plan(w)


def galaxy(error):
    def install(w, monkeypatch):
        monkeypatch.setattr(w.svc.workspace, "collections", raising(error))
        monkeypatch.setattr("ferry.executor.install_collections", raising(error))
        w.svc.settings.executor_socket = "/executor.sock" if isinstance(error, ExecutorError) else None
        original = w.svc.workspace.pull_request

        def checkout(*a):
            path = original(*a)
            (path / "requirements.yml").write_text(f"collections: [{CANARY}]\n")
            return path
        monkeypatch.setattr(w.svc.workspace, "pull_request", checkout)
        plan(w)
    return install


def credentials(error):
    def mint(w, monkeypatch):
        monkeypatch.setattr("ferry.service.job_credentials", raising(error))
        plan(w)
    return mint


def bad_config(w, monkeypatch):
    monkeypatch.setattr("ferry.service.config_mod.load", raising(ValueError(LOUD)))
    plan(w)


def code_host_away(w, monkeypatch):
    def transport(method, url, headers, body):
        if url.endswith("/pulls/1"):
            raise urllib.error.URLError(LOUD)
        return real(method, url, headers, body)
    w.deliver("issue_comment", w.comment_event("/ferry plan"))
    real = w.svc.vcs.client._transport
    monkeypatch.setattr(w.svc.vcs.client, "_transport", transport)
    w.drain()


def unknown_inventory(w, monkeypatch):
    w.svc.jobs.put(Job("plan", 1, w.sha, "james", inventory=CANARY))
    w.drain()


def ansible_failed(w, monkeypatch):
    events, _ = failed_run()
    w.runner.queue = [(json.loads(json.dumps(events).replace("boom", LOUD)), 2)]
    plan(w)


def unreachable(w, monkeypatch):
    w.runner.queue = [([ev_stats(**{"ntp-1": stats(unreachable=1)})], 4)]
    plan(w)


def ansible_gave_up(w, monkeypatch):
    w.runner.queue = [([], 4)]  # e.g. a module that isn't there: no host has a result
    plan(w)


def cut_off(w, monkeypatch):
    w.runner.queue = [([], -9)]
    plan(w)


def blocked_inventory(w, monkeypatch):
    plan(w)
    w.runner.queue = [([], -9)]
    assert apply(w)["cause"] == "cut_off"
    apply(w, approve=False)


def not_started(w, monkeypatch):
    from ferry.runner import RunNotStarted
    monkeypatch.setattr(w.runner, "run", raising(RunNotStarted(LOUD)))
    plan(w)


def unforeseen(w, monkeypatch):
    w.svc.runner_factory = raising(RuntimeError(LOUD))
    plan(w)


def switched_off(w, monkeypatch):
    w.deliver("issue_comment", w.comment_event("/ferry plan"))
    w.svc.settings.allow_commands = ("apply",)
    w.drain()


def nothing_to_unlock(w, monkeypatch):
    w.deliver("issue_comment", w.comment_event("/ferry unlock"))
    w.drain()


@pytest.mark.parametrize("end, result, cause", [
    (unreadable_rules, "refused", "merge_rules_unreadable"),
    (no_approval, "refused", "approval_missing"),
    (no_plan, "refused", "plan_missing"),
    (behind, "refused", "not_up_to_date"),
    (behind_unknown, "refused", "code_host_failed"),
    (unclean_plan, "refused", "plan_not_clean"),
    (policy, "refused", "policy"),
    (locked, "refused", "inventory_locked"),
    (switched_off, "refused", "switched_off"),
    (nothing_to_unlock, "refused", "nothing_to_unlock"),
    (galaxy(GalaxyError(LOUD)), "error", "collections_failed"),
    (galaxy(ExecutorError(LOUD)), "error", "collections_failed"),
    (credentials(CredentialError(LOUD, status=403)), "error", "credentials_failed"),
    (bad_config, "error", "config_invalid"),
    (code_host_away, "error", "code_host_failed"),
    (unknown_inventory, "error", "bad_request"),
    (not_started, "error", "not_started"),
    (unforeseen, "error", OTHER),
    (ansible_failed, "failed", "playbook_failed"),
    (unreachable, "failed", "playbook_failed"),
    (ansible_gave_up, "failed", OTHER),
    (cut_off, "failed", "cut_off"),
    (blocked_inventory, "refused", "inventory_blocked"),
])
def test_jobs_name_the_cause_and_no_text(world, http, monkeypatch, end, result, cause):  # noqa: F811
    end(world, monkeypatch)
    text = get(http, "/jobs")[2]
    job = json.loads(text)["jobs"][0]
    assert (job["result"], job["cause"], job["reason"]) == (result, cause, None)
    assert cause in CAUSES
    if end is not unknown_inventory:  # that name is what the person typed, and `inventory` shows it as before
        assert CANARY not in text and "ERROR" not in text and "http" not in text


def test_a_good_or_skipped_job_has_no_cause(world, http):  # noqa: F811
    assert plan(world)["result"] == "ok"
    assert apply(world)["result"] == "ok"
    world.svc.jobs.put(Job("plan", 1, "0" * 40, "pip"))  # the change moved on
    assert world.drain()[-1]["result"] == "skipped"
    jobs = json.loads(get(http, "/jobs")[2])["jobs"]
    assert [(j["result"], j["cause"]) for j in jobs] == [("skipped", None), ("ok", None), ("ok", None)]


def test_a_run_stopped_at_the_limit_says_so(world, monkeypatch):  # noqa: F811
    real = world.runner.run

    def run(req):
        out = real(req)
        out.timed_out = True
        out.rc = -9
        return out
    monkeypatch.setattr(world.runner, "run", run)
    assert plan(world)["cause"] == "timed_out"


def test_the_inventory_that_stopped_the_others_is_the_cause(repo, tmp_path):
    w = two_inventory_world(repo, tmp_path, runs=(clean_run(), clean_run(), failed_run()))
    assert plan(w)["cause"] is None
    out = apply(w)
    assert out["inventories"]["prod"]["reasons"] and out["cause"] == "playbook_failed"


def test_named_projects_have_a_cause_too(repo, tmp_path):
    (repo / "users.yml").write_text("- name: Users\n  hosts: printers\n  roles: [unused]\n")
    (repo / "ferry.yaml").write_text("playbooks:\n  - {name: site, path: site.yml}\n  - {name: users, path: users.yml}\n"
                                     + (repo / "ferry.yaml").read_text())
    side = Restartable("github", repo, tmp_path, runs=[clean_run(), clean_run(), failed_run()])
    affected_both(side)
    side.planned()
    side.say("/ferry apply")
    assert side.one()["cause"] == "playbook_failed"  # the second project wasn't run because of the first
    side.say("/ferry plan homelab --playbook nope")
    assert side.one()["cause"] == "bad_request"


def test_an_inventory_that_only_waited_is_not_the_cause():
    waited = {"ok": False, "reasons": ["users: not run after earlier failure"], "cause": None}
    failed = {"ok": False, "reasons": [], "cause": "timed_out"}
    assert of_job({"result": "failed", "inventories": {"staging": waited, "prod": failed}}) == "timed_out"
    assert of_job({"result": "refused", "inventories": {"staging": waited}}) == OTHER
    assert of_job({"result": "error", "inventories": {"prod": {**failed, "unsaved": True}}}) == "state_not_saved"
    assert of_job({"result": "failed", "cause": "playbook_failed"}) == "playbook_failed"  # a catch-up


# ---- jobs that a restart or a stop ends ------------------------------------------------------------

def test_a_restart_ends_a_job_with_a_cause(repo, tmp_path, monkeypatch):
    side = Restartable("github", repo, tmp_path)
    side.say("/ferry plan")
    side.killed_at(monkeypatch, side.w.runner, "run")
    side.restart()
    [job] = side.svc.state.jobs()
    assert (job["result"], job["cause"], job["reason"]) == ("error", "restarted", None)


@pytest.mark.parametrize("runs, cause", [((clean_run(), failed_run()), "playbook_failed"),
                                         ((clean_run(), clean_run()), None)])
def test_a_restart_finds_the_cause_in_the_posted_result(repo, tmp_path, monkeypatch, runs, cause):
    side = Restartable("github", repo, tmp_path, runs=list(runs))
    side.planned()
    side.say("/ferry apply")
    side.killed_before_the_row_closes(monkeypatch)
    side.restart()
    assert side.svc.state.jobs()[0]["cause"] == cause


def test_a_stop_ends_waiting_jobs_with_a_cause(repo, tmp_path):
    side = Restartable("github", repo, tmp_path)
    side.say("/ferry plan")
    side.svc.tell_waiting()
    [job] = side.svc.state.jobs()
    assert (job["result"], job["cause"]) == ("error", "restarted")


# ---- operator runs ---------------------------------------------------------------------------------

@pytest.mark.parametrize("change, cause", [
    ({"inventory": "restricted"}, "not_allowed"), ({"inventory": "unknown"}, "bad_request"),
    ({"public_key": "bad"}, "bad_request"), ({"sha": "0" * 40}, "head_moved")])
def test_a_refused_operator_run_has_a_cause(api, change, cause):  # noqa: F811
    assert api.request(data={**api.payload, **change, "reason": LOUD})[0] >= 400
    [job] = api.svc.state.jobs()
    assert (job["result"], job["cause"], job["reason"]) == ("refused", cause, None)


def test_an_operator_run_ends_with_a_cause(api):  # noqa: F811
    def run():
        return api.request(data={**api.payload, "mode": "check", "reason": "try"})[1]
    api.request(f"/api/runs/{run()['run_id']}/finish", data={"ok": True})
    api.request(f"/api/runs/{run()['run_id']}/finish", data={"ok": False, "ended": True, "counts": {"failed_tasks": 1}})
    held = run()
    assert api.request()[0] == 409
    api.now = held["lease_expires_at"]
    api.svc.runs.expire()
    assert [(j["result"], j["cause"], j["reason"]) for j in api.svc.state.jobs() if j["result"] != "issued"] == [
        ("error", "lease_expired", "try"), ("refused", "inventory_locked", None),
        ("failed", "playbook_failed", "try"), ("ok", None, "try")]
    assert {j["cause"] for j in api.svc.state.jobs() if j["result"] == "issued"} == {None}


# ---- the set is closed -----------------------------------------------------------------------------

def test_a_value_from_outside_the_set_is_never_served(world, http):  # noqa: F811
    for cause in (LOUD, "added_later", None):
        world.svc.state.record_job({"action": "plan", "result": "refused", "cause": cause})
    assert [j["cause"] for j in json.loads(get(http, "/jobs")[2])["jobs"]] == [None, OTHER, OTHER]


def test_only_known_values_can_be_named():
    with pytest.raises(ValueError):
        Why(LOUD, "text")
    with pytest.raises(ValueError), because(LOUD):
        pass
    error = RuntimeError(LOUD)
    error.cause = LOUD
    assert cause_of(error) == cause_of(LOUD) == cause_of(None) == known([LOUD]) == OTHER
    assert all(re.fullmatch("[a-z_]+", name) for name in CAUSES)


def test_a_why_is_its_text_everywhere_else():
    why = Why("policy", "text")
    assert why == "text" and json.dumps([why]) == '["text"]' and f"{why}" == "text"
    assert cause_of(why) == "policy" and cause_of(ValueError(why)) == "policy" and cause_of(f"{why}!") == OTHER


def test_the_innermost_cause_of_an_error_counts():
    with pytest.raises(CredentialError) as e, because("collections_failed"):
        raise CredentialError("x")
    assert cause_of(e.value) == "credentials_failed"
    with pytest.raises(KeyError) as e, because("collections_failed"):
        raise KeyError("x")
    assert cause_of(e.value) == "collections_failed"


def test_the_docs_list_every_value():
    text = (Path(__file__).parents[1] / "docs/operations.md").read_text()
    table = text.split("### Why a job was refused or failed")[1].split("\n## ")[0]
    rows = re.findall(r"^\| `([a-z_]+)` \| ([^|]+) \| (.+) \|$", table.split("|---|---|---|")[1], re.M)
    assert rows == [(name, KINDS[kind], text) for name, (kind, text) in CAUSES.items()]


def test_every_kind_of_case_can_be_told_apart():
    """Who watches ferry from outside: act on the change, wait, look at the hosts, ferry's setup, or the run."""
    assert {kind for kind, _ in CAUSES.values()} == set(KINDS)
    kinds = {cause: kind for cause, (kind, _) in CAUSES.items()}
    for kind, causes in {
            "change": ["approval_missing", "plan_missing", "plan_outdated", "plan_not_clean", "not_up_to_date"],
            "wait": ["inventory_locked"], "hosts": ["inventory_blocked", "cut_off", "timed_out", "lease_expired"],
            "ferry": ["merge_rules_unreadable", "collections_failed", "credentials_failed"],
            "run": ["playbook_failed"]}.items():
        assert {kinds[c] for c in causes} == {kind}


def test_a_host_that_ansible_gave_up_on_is_not_a_failed_task():
    assert ran(timed_out=False, ended=True, failed=0) == OTHER
    assert of_record({"counts": {"failed_tasks": 1}, "ended": True}) == "playbook_failed"
    assert of_record({"counts": {"failed_tasks": 1}, "ended": False}) == "cut_off"
    assert of_record({"killed_at_limit": True, "ended": False}) == "timed_out"
    assert of_record({}) == OTHER


# ---- the state file, forward and back --------------------------------------------------------------

def quoted(names):
    return ", ".join(f'"{n}"' for n in names)


def as_0210(db):
    """The jobs table as 0.21.0 made it."""
    db.execute("ALTER TABLE jobs DROP COLUMN cause")


def write_0210(db, **job):
    cols = [c for c in FIELDS_0210 if c != "id"]
    db.execute(f"INSERT INTO jobs ({quoted(cols)}) VALUES ({', '.join('?' * len(cols))})", [job.get(c) for c in cols])


def test_a_file_from_0210_opens_and_0210_works_on_a_new_one(tmp_path):
    path = tmp_path / "state.db"
    SQLiteState(path).record_job({"action": "apply", "pr": 1, "result": "refused"})
    with closing(sqlite3.connect(path)) as db:
        as_0210(db)
        db.commit()
    state = SQLiteState(path)
    assert [(j["result"], j["cause"]) for j in state.jobs()] == [("refused", None)]
    state.record_job({"action": "apply", "pr": 1, "result": "refused", "cause": "policy"})
    with closing(sqlite3.connect(path)) as db:  # back to 0.21.0: it names its columns, and leaves this one alone
        assert db.execute(f"SELECT {quoted(FIELDS_0210)} FROM jobs").fetchall()
        write_0210(db, action="plan", pr=2, result="error")
        db.commit()
    assert [j["cause"] for j in SQLiteState(path).jobs()] == [None, "policy", None]


def test_the_state_in_s3_keeps_the_cause_and_takes_a_state_from_0210():
    store = FakeS3()
    initialized(store)
    old = owner(store)
    assert old.claim()
    old.state.initialize()
    old.state.record_job({"action": "apply", "pr": 1, "result": "refused"})
    with closing(sqlite3.connect(old.path)) as db:
        as_0210(db)
        db.commit()
    old.persist()
    old.release()
    new = owner(store)
    assert new.claim()
    new.state.initialize()
    assert new.state.jobs()[0]["cause"] is None
    new.state.record_job({"action": "plan", "pr": 1, "result": "error", "cause": "collections_failed"})
    new.release()
    last = owner(store)
    assert last.claim()
    assert [j["cause"] for j in last.state.jobs()] == ["collections_failed", None]
    last.release()


def test_state_in_memory_keeps_it_too():
    state = MemoryState()
    job = state.open_job({"action": "plan", "pr": 1})
    state.update_job(job, {"result": "error", "cause": "restarted"})
    assert state.jobs()[0]["cause"] == "restarted"
