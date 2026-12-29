"""One save of an apply fails, at every step in turn. What people are told has to be what happened."""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

from test_restart import Restartable, kind  # noqa: F401
from test_s3serve_audit import AuditS3, configure, snapshot
from test_service import clean_run

from ferry import render
from ferry.locks import Lock
from ferry.runner import AnsibleRunner, RunRequest
from ferry.s3state import Away
from ferry.service import Job


class Store(AuditS3):
    """The store is away for `times` saves of the state, from the `first` one on."""
    first, times, saves = None, 0, 0


def world(kind, repo, path):
    fresh = shutil.copytree(repo, path / "repo")  # each step starts from the same repository
    side = Restartable(kind, fresh, path, runs=[clean_run(), clean_run()])
    store = Store()
    current = configure(side.w, store)
    side.svc.settings.job_timeout_minutes = 1
    side.svc.settings.commit_status = True
    side.svc._inventories = ("homelab",)
    current.pause = lambda: None
    side.planned("/ferry plan homelab")
    save = current.remote.save

    def counted(path):
        store.saves += 1
        store.away = store.first is not None and store.first <= store.saves < store.first + store.times
        try:
            return save(path)
        finally:
            store.away = False

    current.remote.save = counted
    return side, store, current


def person(side):
    """The commenter is a person's account: only those release a block."""
    if side.gitlab:
        side.w.gl.routes[("GET", "/users/1")] = dict(username=side.first, bot=False)
    else:
        side.w.gh.routes[("GET", f"/users/{side.first}")] = dict(login=side.first, type="User")


def apply_with_failure(kind, repo, path, first, times):
    side, store, current = world(kind, repo, path)
    try:
        before, plans = len(side.bodies()), len(side.runner.requests)
        side.say("/ferry apply homelab")  # its own saves aren't the subject: a webhook that isn't saved is refused
        store.saves, store.first, store.times = 0, first, times
        [result] = side.w.drain()
        saves = store.saves
        store.first = None
        current.persist()
        ran = len(side.runner.requests) - plans
        told = side.bodies()[before:]
        markers = [m[1] for body in told if (m := render.trusted_marker(body, side.svc.marker_key())) and m[0] == "apply"]
        where = f"save {first} of {saves}, {times} times: {result}\n" + "\n---\n".join(told)
        state, description = side.statuses("ferry/apply: homelab")[-1]
        assert not side.svc.state.unfinished_jobs(), where
        assert side.svc.state.blocks() == [], where  # nothing was cut off
        assert side.svc.state.safety_rows("running") == [], where
        assert ran in (0, 1), where
        if ran:
            assert [m["ok"] for m in markers] == [True], where
            assert result["ok"] and state == "success", where + f"\n{state}: {description}"
            assert "couldn't finish" not in "\n".join(told), where
        else:
            assert markers == [] and not result["ok"], where
            assert state not in ("success", "running", "pending"), where + f"\n{state}: {description}"
            assert "Ansible wasn't started" in told[-1] or "Nothing ran" in told[-1], where
        return saves, ran
    finally:
        store.first = None
        current.release()


@pytest.mark.parametrize("times", [1, 3])
def test_a_failed_save_never_changes_what_is_told(kind, repo, tmp_path_factory, times):  # noqa: F811
    tmp_path = tmp_path_factory.mktemp("steps")  # not below the repository, which is copied for each step
    steps, ran = apply_with_failure(kind, repo, tmp_path / "none", None, 0)
    assert ran == 1 and steps > 10
    seen = {apply_with_failure(kind, repo, tmp_path / str(step), step, times)[1] for step in range(1, steps + 1)}
    assert seen == {0, 1}  # some before the start, some after it


def test_an_error_in_the_worker_does_not_end_it(kind, repo, tmp_path_factory, monkeypatch):  # noqa: F811
    """A ferry without a worker would be ready and take comments, and nothing would run."""
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    stop, ran = threading.Event(), []

    def run_job(job):
        ran.append(job.action)
        if len(ran) == 1:
            raise OSError("unexpected")
        stop.set()

    try:
        monkeypatch.setattr(side.svc, "run_job", run_job)
        monkeypatch.setattr(side.svc, "scan_changes", lambda: True)
        side.svc.jobs.put(Job("drift"))
        side.svc.jobs.put(Job("drift"))
        thread = threading.Thread(target=side.svc.worker, args=(stop,), daemon=True)
        thread.start()
        thread.join(15)
        assert not thread.is_alive() and len(ran) == 2
    finally:
        stop.set()
        current.release()


STOP = """
import logging, sys, threading, time
from pathlib import Path
from ferry.service import Job, serve
from test_service import World
from test_s3serve_recovery import attach
from test_s3state import FakeS3
logging.basicConfig(level=logging.INFO)
root, away = Path(sys.argv[2]), sys.argv[3] != "reachable"
world, store = World(Path(sys.argv[1]), root / "world"), FakeS3()
current = attach(world, store)
if sys.argv[3] == "away":
    current.remote.LENGTH, current.remote.VALID = 6, 5
world.svc.scan_changes = lambda: True
def run_job(job):
    (root / "running").touch()
    while not (root / "release").exists():
        time.sleep(.05)
    world.svc._active = None
world.svc.run_job = run_job
def two_jobs(**kwargs):  # after the takeover: they are this copy's own
    if (root / "queued").exists():
        return
    (root / "queued").touch()
    for number in (1, 2):
        job = Job("plan", 1, world.sha, "james", id=world.svc.state.open_job(dict(action="plan", pr=1, sha=world.sha, started=1.0)))
        job.seq = number
        job.ack = world.svc.vcs.post_note(1, "queued").id  # as the intake answers a comment
        world.svc._pending[number] = job
        world.svc.jobs.put(job)
world.svc.recover_acks = two_jobs
def outage():
    while not (root / "running").exists():
        time.sleep(.05)
    store.away = away
    (root / "away").touch()
    if sys.argv[3] == "back":  # during the stop, after the waiting job couldn't be saved
        while not (root / "release").exists():
            time.sleep(.05)
        time.sleep(2)  # the job is over by now, and the last save and the release are waiting
        store.away = False
threading.Thread(target=outage, daemon=True).start()
serve(world.svc, "127.0.0.1", 0)
"""


@pytest.mark.parametrize("store", ["away", "back", "reachable"])
def test_a_stop_ends_with_a_waiting_job_also_without_the_store(repo, tmp_path, store):
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root / "src") + os.pathsep + str(root / "tests")}
    with (tmp_path / "log").open("w") as output, subprocess.Popen(
            [sys.executable, "-c", STOP, str(repo), str(tmp_path), store], cwd=root, env=env, stdout=output,
            stderr=subprocess.STDOUT) as process:
        try:
            for name in ("running", "away"):
                for _ in range(200):
                    if (tmp_path / name).exists():
                        break
                    time.sleep(.05)
                assert (tmp_path / name).exists(), (tmp_path / "log").read_text()[-3000:]
            process.send_signal(signal.SIGTERM)
            time.sleep(1)
            assert process.poll() is None  # the running job ends first
            (tmp_path / "release").touch()
            code = process.wait(25)  # the lease is over after 6 s here, 60 in earnest
        finally:
            if process.poll() is None:
                process.kill()
    log = (tmp_path / "log").read_text()
    assert (code == 0) == (store != "away"), log[-3000:]


def test_the_s3_key_stays_out_of_playbooks(tmp_path, monkeypatch):
    seen = tmp_path / "environment"
    playbook = tmp_path / "ansible-playbook"
    playbook.write_text(f"#!{sys.executable}\nimport os\nopen({str(seen)!r}, 'w').write(repr(dict(os.environ)))\n")
    playbook.chmod(0o755)
    monkeypatch.setenv("FERRY_S3_ACCESS_KEY_ID", "id-for-this-test")
    monkeypatch.setenv("FERRY_S3_SECRET_KEY", "secret-for-this-test")
    monkeypatch.setenv("ORDINARY", "stays")
    AnsibleRunner(tmp_path, "FERRY_HOST_BUSY", ansible_playbook=str(playbook)).run(RunRequest("site.yml", "inventory"))
    assert "stays" in seen.read_text()
    assert "for-this-test" not in seen.read_text()


@pytest.mark.parametrize("holder", ["drift", "catchup"])
def test_a_former_owners_scheduled_run_becomes_a_block(kind, repo, tmp_path_factory, holder):  # noqa: F811
    """It may still go on, on the other node: no time and no restart lifts that, only a person."""
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc, blocks, start = side.svc, side.svc.inventory_blocks, side.svc.clock()
    now = [start]
    svc.clock = lambda: now[0]
    person(side)
    try:
        svc.locks.release_all(1)
        assert svc.locks.try_acquire(Lock("homelab", holder, side.w.sha, "schedule", start - 60)) is None
        saves = store.saves
        blocks._take_over()
        assert store.saves == saves + 1  # never the one without the other
        with snapshot(store) as saved:
            assert saved.execute("SELECT count(*) FROM locks").fetchone() == (0,)
        assert svc.locks.held(holder) == []
        [row] = svc.state.blocks()
        assert row["left_running"] == holder and row["inventory"] == "homelab"
        now[0] += 7 * 86400
        svc.recover_drift()
        blocks.recover(startup=True)  # the next takeover
        assert [r["code"] for r in svc.state.blocks()] == [row["code"]]
        why = blocks.refusal("homelab")
        assert ("cut-off drift run:" if holder == "drift" else "cut-off catch-up:") in why
        assert f"/ferry release homelab {row['code']} --unverified REASON" in why
        assert "ran in check mode" in why and "Tasks may still be running" not in why
        assert ("through its report" in why) is (holder == "drift")
        # An apply is refused before Ansible, a plan isn't.
        now[0] = start + 1  # the comments below are from now, not a week old
        plans = len(side.runner.requests)
        assert side.say("/ferry apply homelab")[0] == 202
        [result] = side.w.drain()
        assert not result["ok"] and len(side.runner.requests) == plans
        assert "is blocked after a cut-off" in side.bodies()[-1]
        side.say("/ferry plan homelab")
        side.w.drain()
        assert side.runner.requests[-1].check and len(side.runner.requests) == plans + 1
        # Only with the flag, and then the inventory is free.
        side.say(f"/ferry release homelab {row['code']} looked at it")
        assert "can't tell whether that run still goes on" in side.bodies()[-1] and svc.state.blocks() == [row]
        side.say(f"/ferry release homelab {row['code']} --unverified looked at the other node")
        assert svc.state.blocks() == []
        assert svc.state.block_audit()[-1]["verified"] is False
    finally:
        svc.clock = lambda: start
        current.release()


TAKEOVER = """
import os, signal, sys, threading, time
from pathlib import Path
from ferry.locks import Lock
from ferry.service import serve
from test_service import World
from test_s3serve_recovery import attach
from test_s3state import FakeS3
root = Path(sys.argv[2])
world = World(Path(sys.argv[1]), root / "world")
current = attach(world, FakeS3())
svc = world.svc
svc.scan_changes = lambda: True
assert svc.locks.try_acquire(Lock("homelab", "drift", world.sha, "schedule", 1.0)) is None
def look():  # as soon as this copy takes work
    while svc.standby or not current.ready():
        time.sleep(.01)
    (root / "seen").write_text(f"{[r['left_running'] for r in svc.state.blocks()]} {svc.locks.held('drift')}")
    os.kill(os.getpid(), signal.SIGTERM)
svc.standby = True
threading.Thread(target=look, daemon=True).start()
serve(svc, "127.0.0.1", 0)
"""


def test_serve_blocks_what_a_former_drift_run_may_still_touch(repo, tmp_path):
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root / "src") + os.pathsep + str(root / "tests")}
    run = subprocess.run([sys.executable, "-c", TAKEOVER, str(repo), str(tmp_path)], cwd=root, env=env, timeout=60,
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[-3000:]
    assert (tmp_path / "seen").read_text() == "['drift'] []"


@pytest.mark.parametrize("lost", ["never", "before", "during"])
def test_drift_starts_nothing_on_hosts_without_the_lease(kind, repo, tmp_path_factory, lost):  # noqa: F811
    """Its report is a real run (check=False), and the check run before it can outlast the lease."""
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc, runner = side.svc, side.runner
    svc.settings.drift_write_report = True
    owns, run, acquire = current.remote.may_start, runner.run, svc.locks.try_acquire
    try:
        svc.locks.release_all(1)

        def lose(done):
            current.remote.may_start = lambda: False
            return done

        if lost == "before":
            svc.locks.try_acquire = lambda lock: lose(acquire(lock))
        if lost == "during":
            runner.run = lambda request: lose(run(request))
        before = len(runner.requests)
        svc.jobs.put(Job("drift"))
        [result] = side.w.drain()
        started = [Path(request.playbook).name for request in runner.requests[before:]]
        assert started == {"never": ["site.yml", "drift_report.yml"], "before": [], "during": ["site.yml"]}[lost], result
        assert result["ok"] is (lost != "before")
    finally:
        current.remote.may_start = owns
        svc.locks.try_acquire = acquire
        current.release()


@pytest.mark.parametrize("action", ["plan", "drift"])
def test_after_a_refused_plan_a_failed_save_still_counts(kind, repo, tmp_path_factory, action):  # noqa: F811
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc, owns = side.svc, current.remote.may_start
    try:
        if action == "drift":
            svc.locks.release_all(1)
        before, refused = len(side.runner.requests), []

        def lost():
            refused.append(1)
            return False

        svc.jobs.put(Job(action, 1, side.w.sha, side.first, inventory="homelab") if action == "plan" else Job("drift"))
        guard = svc._start_guard

        def start(*args, **kwargs):  # only right before Ansible, so that the job gets there
            current.remote.may_start = lost
            try:
                return guard(*args, **kwargs)
            finally:
                current.remote.may_start = owns

        svc._start_guard = start
        [result] = side.w.drain()
        assert refused and not result["ok"] and len(side.runner.requests) == before
        store.saves, store.first, store.times = 0, 1, 9
        with pytest.raises(Away):
            svc.state.safety_put("plan_hosts", "homelab:1", {"inventory": "homelab"})
    finally:
        store.first = None
        current.remote.may_start = owns
        current.release()


def test_a_catch_up_cut_off_while_applying_is_one_block(kind, repo, tmp_path_factory):  # noqa: F811
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc = side.svc
    try:
        svc.locks.release_all(1)
        assert svc.locks.try_acquire(Lock("homelab", "catchup", side.w.sha, "schedule", svc.clock())) is None
        svc.state.safety_put("running", "cutoff", dict(run_id="cutoff", inventory="homelab", sha=side.w.sha, pr=1,
                                                       job=None, hosts=["ntp-1"], started=svc.clock(), deadline=None))
        svc.inventory_blocks.recover(startup=True)
        assert [row["run_id"] for row in svc.state.blocks()] == ["cutoff"]
        assert svc.locks.held("catchup") == []
    finally:
        current.release()


@pytest.mark.parametrize("holder", ["drift", "catchup"])
def test_an_older_cut_off_apply_does_not_hide_a_scheduled_run(kind, repo, tmp_path_factory, holder):  # noqa: F811
    """Drift goes on beside a block, and the block's running row stays with it: each run is released for itself."""
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc, blocks, now = side.svc, side.svc.inventory_blocks, side.svc.clock()
    person(side)
    try:
        svc.locks.release_all(1)
        svc.state.safety_put("running", "older", dict(run_id="older", inventory="homelab", sha=side.w.sha, pr=1, job=1,
                                                      hosts=["ntp-1"], started=now - 99, deadline=now - 1))
        blocks.recover(startup=True)  # the second owner
        [older] = svc.state.blocks()
        assert svc.locks.try_acquire(Lock("homelab", holder, side.w.sha, "schedule", now - 50)) is None
        blocks.recover(startup=True)  # the third
        [scheduled] = [row for row in svc.state.blocks() if row.get("left_running")]
        assert scheduled["left_running"] == holder and len(svc.state.blocks()) == 2 and svc.locks.held(holder) == []
        why = blocks.refusal("homelab")
        assert older["code"] in why and scheduled["code"] in why and "cut-off apply" in why
        assert "ran in check mode" in why and "The apply may have left hosts half changed" in why
        side.say(f"/ferry release homelab {older['code']} looked at the first machine")
        assert svc.state.blocks() == [scheduled]
        plans = len(side.runner.requests)
        side.say("/ferry plan homelab")
        side.say("/ferry apply homelab")
        side.w.drain()
        assert [request.check for request in side.runner.requests[plans:]] == [True]  # no apply yet
        side.say(f"/ferry release homelab {scheduled['code']} --unverified looked at the second machine")
        assert svc.state.blocks() == [] and blocks.refusal("homelab") is None
    finally:
        current.release()


@pytest.mark.parametrize("change", [{}, {"job": 7}, {"sha": "0" * 40}, {"started": -60}, {"inventory": "other"},
                                    {"holder": "drift"}, {"blocked": True}])
def test_only_the_apply_under_the_catch_ups_own_lock_stands_for_it(kind, repo, tmp_path_factory, change):  # noqa: F811
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc, now = side.svc, side.svc.clock()
    change, blocked = dict(change), change.get("blocked")
    holder = change.pop("holder", "catchup")
    alone = not change and holder == "catchup"
    change.pop("blocked", None)
    try:
        svc.locks.release_all(1)
        assert svc.locks.try_acquire(Lock("homelab", holder, side.w.sha, "schedule", now)) is None
        row = dict(run_id="cutoff", inventory="homelab", sha=side.w.sha, pr=1, job=None, hosts=["ntp-1"], deadline=None)
        row.update(change, started=now + change.get("started", 1))
        svc.state.safety_put("running", "cutoff", row)
        if blocked:  # an owner in between has seen it already: then it's not of this lock
            svc.inventory_blocks.recover()
        svc.inventory_blocks.recover(startup=True)
        scheduled = [r for r in svc.state.blocks() if r.get("left_running")]
        assert len(scheduled) == (0 if alone else 1)
        assert [r["run_id"] for r in svc.state.blocks() if not r.get("left_running")] == ["cutoff"]
    finally:
        current.release()


@pytest.mark.parametrize("holder", ["drift", "catchup", 1, "run:0123 (someone)"])
def test_a_lock_whose_save_fails_is_nobodys(kind, repo, tmp_path_factory, holder):  # noqa: F811
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc = side.svc
    try:
        svc.locks.release_all(1)
        store.saves, store.first, store.times = 0, 1, 1
        with pytest.raises(Away):
            svc.locks.try_acquire(Lock("homelab", holder, side.w.sha, "schedule", svc.clock()))
        store.first = None
        assert svc.locks.get("homelab") is None
        current.persist()
        with snapshot(store) as saved:
            assert saved.execute("SELECT count(*) FROM locks").fetchone() == (0,)
        assert svc.locks.try_acquire(Lock("homelab", 2, side.w.sha, "someone", svc.clock())) is None
        # Somebody else's lock stays theirs, whatever this copy can save.
        store.saves, store.first = 0, 1
        with pytest.raises(Away):
            svc.locks.try_acquire(Lock("homelab", holder, side.w.sha, "schedule", svc.clock()))
        store.saves = 0
        with pytest.raises(Away):  # the holder asks again
            svc.locks.try_acquire(Lock("homelab", 2, side.w.sha, "someone", svc.clock()))
        assert svc.locks.held(2) == ["homelab"]
    finally:
        store.first = None
        current.release()


def test_a_drift_run_with_one_failed_save_leaves_the_inventory_free(kind, repo, tmp_path_factory):  # noqa: F811
    """No crash, only one save that fails, at every step in turn: the next plan and apply go through."""
    tmp_path, free = tmp_path_factory.mktemp("steps"), []

    def drift(path, first):
        side, store, current = world(kind, repo, path)
        svc = side.svc
        try:
            svc.locks.release_all(1)
            svc.settings.drift_write_report = False
            svc.jobs.put(Job("drift"))
            store.saves, store.first, store.times = 0, first, 1
            [result] = side.w.drain()
            saves, store.first = store.saves, None
            current.persist()
            where = f"save {first} of {saves}: {result}"
            assert svc.locks.held("drift") == [] and svc.state.blocks() == [], where
            assert svc.locks.try_acquire(Lock("homelab", 1, side.w.sha, "someone", svc.clock())) is None, where
            free.append(first)
            return saves
        finally:
            store.first = None
            current.release()

    steps = drift(tmp_path / "none", None)
    assert steps >= 3
    for step in range(1, steps + 1):
        drift(tmp_path / str(step), step)
    assert len(free) == steps + 1


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("executor", [False, True])
def test_a_plan_a_former_owner_left_running_blocks_applies(kind, repo, tmp_path_factory, closed, executor):  # noqa: F811
    """No lock says so: a closed change loses its lock, and the same change can plan and apply again."""
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc, blocks = side.svc, side.svc.inventory_blocks
    person(side)
    svc.settings.executor_socket = "/nowhere" if executor else None
    try:
        assert svc.locks.held(1) == ["homelab"]
        plan = svc.state.open_job(dict(action="plan", pr=1, sha=side.w.sha, inventory="homelab", started=svc.clock()))
        svc.state.update_job(plan, {"result": "running"})
        ended = svc.state.open_job(dict(action="plan", pr=1, sha=side.w.sha, inventory="homelab", started=svc.clock()))
        svc.state.update_job(ended, {"result": "ok"})
        queued = svc.state.open_job(dict(action="plan", pr=1, sha=side.w.sha, inventory="homelab", started=svc.clock()))
        for _ in range(2):  # the second one before the first had closed the job
            blocks.recover(startup=True)
        [row] = svc.state.blocks()
        assert (row["left_running"], row["job"], row["inventory"]) == ("plan", plan, "homelab") and queued != plan
        svc.recover_acks()
        assert any("is blocked after a cut-off plan" in body for body in side.bodies())
        if closed:
            svc._unlock(Job("unlock", 1, side.w.sha, "", still_open=False, restored=True))
            assert svc.locks.held(1) == []
        assert blocks.refusal("homelab")
        side.say(f"/ferry release homelab {row['code']} looked at it")
        assert svc.state.blocks() == [row]
        side.say(f"/ferry release homelab {row['code']} --unverified looked at the old machine")
        assert svc.state.blocks() == []
        svc.state.update_job(plan, {"result": "running"})  # its change couldn't be read, so it was never closed
        blocks.recover(startup=True)
        assert svc.state.blocks() == []  # released is released
    finally:
        current.release()


@pytest.mark.parametrize("name", ["site.one", "eu/site"])
def test_an_inventorys_name_in_a_blocks_id_stops_nothing(kind, repo, tmp_path_factory, name):  # noqa: F811
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc, blocks = side.svc, side.svc.inventory_blocks
    try:
        svc.locks.release_all(1)
        assert svc.locks.try_acquire(Lock(name, 1, side.w.sha, "someone", svc.clock())) is None
        plan = svc.state.open_job(dict(action="plan", pr=1, sha=side.w.sha, inventory=name, started=svc.clock()))
        svc.state.update_job(plan, {"result": "running"})
        blocks.recover(startup=True)
        assert name in blocks.refusal(name) and blocks.refusal("homelab") is None
        svc.recover_acks()
        assert svc.state.unfinished_jobs() == []
        assert any("is blocked after a cut-off plan" in body for body in side.bodies())
    finally:
        current.release()


WAITING = """
import os, signal, sys, threading, time
from pathlib import Path
from ferry.service import serve
from test_service import World
from test_s3serve import initialized, owner
from test_s3state import FakeS3
root, when = Path(sys.argv[2]), sys.argv[3]
world, store = World(Path(sys.argv[1]), root / "world"), FakeS3()
initialized(store)
other = owner(store)
assert other.claim()
current, svc = owner(store), world.svc
svc.state, svc.locks = current.state, current.locks
svc.scan_changes = lambda: True
def look():
    try:
        if when == "waiting":  # it has seen the other's lease for a while
            time.sleep(2)
        store.away = True
        ready.set()
        time.sleep(4)
        store.away = False
        (root / "seen").write_text(f"{svc.stopping.is_set()} {svc.standby}")
        time.sleep(2)
        other.release()
        end = time.monotonic() + 30
        while (svc.standby or not current.ready()) and time.monotonic() < end:
            time.sleep(.05)
        (root / "seen").write_text((root / "seen").read_text() + f" {svc.standby}")
    finally:
        os.kill(os.getpid(), signal.SIGTERM)
ready = threading.Event()
threading.Thread(target=look, daemon=True).start()
if when == "start":
    ready.wait()
serve(svc, "127.0.0.1", 0)
"""


@pytest.mark.parametrize("when", ["start", "waiting"])
def test_a_waiting_copy_outlives_an_outage(repo, tmp_path, when):
    """If it ended, only the platform would decide whether a copy waits once the store is back."""
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root / "src") + os.pathsep + str(root / "tests")}
    run = subprocess.run([sys.executable, "-c", WAITING, str(repo), str(tmp_path), when], cwd=root, env=env, timeout=90,
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[-3000:]
    assert (tmp_path / "seen").read_text() == "False True False", run.stderr[-3000:]


REFUSED = """
import sys, threading, time
from pathlib import Path
import ferry.service
from ferry.s3store import AccessDenied, WriteRefused
from test_service import World
from test_s3serve import initialized, owner
from test_s3state import FakeS3
root, what = Path(sys.argv[2]), sys.argv[3]
world, store = World(Path(sys.argv[1]), root / "world"), FakeS3()
initialized(store)
current, svc = owner(store), world.svc
svc.state, svc.locks = current.state, current.locks
svc.scan_changes = lambda: True
ferry.service.REFUSED_SECONDS = 3
svc.standby = True
get, replace, asked = store.get, store.replace, []
rotated = what == "rotated"
def refuse(kind, real, *args):
    if args[0] == "lease" and (kind == what or rotated and kind == "read" and len(asked) < 2):
        asked.append(time.monotonic())
        raise AccessDenied(status=403, code="AccessDenied") if kind == "read" else WriteRefused(
            type("S", (), {"key": "lease"})(), 400, "InvalidRequest")
    return real(*args)
store.get = lambda *args: refuse("read", get, *args)
store.replace = lambda *args: refuse("write", replace, *args)
store.retry = lambda save: refuse("write", None, save.key)
def note():
    (root / "note").write_text(f"{svc.standby} {len(asked) > 1} {svc.stopping.is_set()}")
    (root / "note").replace(root / "seen")  # whole, or not there
def look():  # only for a copy that goes on; one that ends would take this thread with it
    end = time.monotonic() + 12
    while svc.standby and time.monotonic() < end:
        if svc.stopping.is_set():
            return
        time.sleep(.05)
    note()
threading.Thread(target=look, daemon=True).start()
try:
    ferry.service.serve(svc, "127.0.0.1", 0)
except BaseException as error:
    note()
    (root / "error").write_text(str(error))
    raise
"""


@pytest.mark.parametrize("what", ["read", "write", "rotated"])
def test_a_waiting_copy_that_stays_refused_ends(repo, tmp_path, what):
    """A refusal isn't an outage: it doesn't end by itself, except when the rotated key is loaded."""
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root / "src") + os.pathsep + str(root / "tests")}
    with (tmp_path / "log").open("w") as output, subprocess.Popen(
            [sys.executable, "-c", REFUSED, str(repo), str(tmp_path), what], cwd=root, env=env, stdout=output,
            stderr=subprocess.STDOUT) as process:
        try:
            for _ in range(600):
                if (tmp_path / "seen").exists():
                    break
                time.sleep(.05)
            seen = (tmp_path / "seen").read_text()
            if seen.endswith("False"):
                process.send_signal(signal.SIGTERM)
            code = process.wait(20)
        finally:
            if process.poll() is None:
                process.kill()
    log = (tmp_path / "log").read_text()
    assert seen == ("False True False" if what == "rotated" else "True True True"), log[-3000:]
    assert (tmp_path / "error").exists() is (what != "rotated"), log[-3000:]
    assert (code != 0) is (what != "rotated"), log[-3000:]
    assert "refused" in log


def test_a_plan_that_had_no_lock_yet_leaves_no_block(kind, repo, tmp_path_factory):  # noqa: F811
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc = side.svc
    try:
        svc.locks.release_all(1)
        plan = svc.state.open_job(dict(action="plan", pr=1, sha=side.w.sha, started=svc.clock()))
        svc.state.update_job(plan, {"result": "running"})
        svc.inventory_blocks.recover(startup=True)
        assert svc.state.blocks() == []
    finally:
        current.release()


@pytest.mark.parametrize("executor", [False, True])
def test_a_passed_job_limit_is_no_claim_that_ansible_ended(kind, repo, tmp_path_factory, executor):  # noqa: F811
    """Without an executor nobody enforces the limit of a ferry that was killed. The answer has to say so."""
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc = side.svc
    person(side)
    try:
        svc.state.safety_put("running", "cutoff", dict(run_id="cutoff", inventory="homelab", sha=side.w.sha, pr=1, job=1,
            hosts=["ntp-1"], started=svc.clock() - 99, deadline=svc.clock() - 1, executor=executor))
        why = svc.inventory_blocks.refusal("homelab")
        assert ("check the machine it ran on for ansible-playbook" in why) is not executor
        [row] = svc.state.blocks()
        side.say(f"/ferry release homelab {row['code']} looked at it")
        assert svc.state.blocks() == []
        assert ("that Ansible itself ended wasn't checked" in side.bodies()[-1]) is not executor
    finally:
        current.release()


def test_a_plan_whose_ansible_cannot_start_says_so_whatever_save_fails(kind, repo, tmp_path_factory):  # noqa: F811
    """The job fails anyway, and one save on the way to telling people fails too."""
    tmp_path = tmp_path_factory.mktemp("steps")

    def plan(path, first):
        side, store, current = world(kind, repo, path)
        try:
            def cannot_start(request):
                raise OSError("ansible-playbook isn't there")

            before = len(side.bodies())
            side.say("/ferry plan homelab")
            side.runner.run = cannot_start
            store.saves, store.first, store.times = 0, first, 1
            [result] = side.w.drain()
            saves, store.first = store.saves, None
            current.persist()
            where = f"save {first} of {saves}: {result}\n" + "\n---\n".join(side.bodies()[before:])
            state, description = side.statuses("ferry/plan: homelab")[-1]
            assert not result["ok"] and result["error"], where
            assert state in ("error", "failed", "failure"), where + f"\n{state}: {description}"
            assert side.svc.state.unfinished_jobs() == [], where
            assert len(side.bodies()) > before, where
            return saves
        finally:
            store.first = None
            current.release()

    steps = plan(tmp_path / "none", None)
    assert steps > 5
    for step in range(1, steps + 1):
        plan(tmp_path / str(step), step)


def test_a_refused_audit_record_does_not_keep_the_intake_closed(kind, repo, tmp_path_factory):  # noqa: F811
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    refused = threading.Event()

    def flush():
        refused.set()
        raise Away()

    try:
        assert current.accepting()
        current.audit_store.flush = flush
        store.saves, store.first, store.times = 0, 1, 1
        with pytest.raises(Away):
            current.persist()
        assert not current.accepting()
        deadline = time.monotonic() + 15
        while not current.accepting() and time.monotonic() < deadline:
            time.sleep(.05)
        assert current.accepting() and not current.dirty
        assert refused.wait(5)  # and the record is still tried
    finally:
        store.first = None
        current.release()


def test_a_late_result_says_who_applied(kind, repo, tmp_path_factory, monkeypatch):  # noqa: F811
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    rows, finish = [], current.finish
    monkeypatch.setattr(current, "finish", lambda row, *a, **kw: (rows.append(dict(row)), finish(row, *a, **kw))[1])
    try:
        side.say("/ferry apply homelab")
        [result] = side.w.drain()
        assert result["ok"]
        [row] = rows
        assert render.trusted_marker(row["marker"], side.svc.marker_key())[1]["user"] == side.first
        job = Job("apply", 1, side.w.sha, "", inventory="homelab", id=row["job"])
        shown = []
        monkeypatch.setattr(side.svc, "_status", lambda *a: shown.append(a[-1]))
        side.svc._recover_statuses(job, {**row, "ok": True}, [])
        side.svc._recover_statuses(job, {**row, "ok": True, "user": None}, [])
        assert shown == [f"applied by {side.first}", "applied"]
    finally:
        current.release()


def test_the_notice_about_a_waiting_result_stays_with_its_job(kind, repo, tmp_path_factory):  # noqa: F811
    """A later job's save that hangs says nothing on the change of an earlier apply."""
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    try:
        side.say("/ferry apply homelab")
        [result] = side.w.drain()
        assert result["ok"]
        before, now, failures = side.bodies(), [0.0], [3]
        current.remote.clock, clock = (lambda: now[0]), current.remote.clock

        def save():
            if failures[0]:
                failures[0] -= 1
                now[0] += 61
                raise Away()

        current._persist, current.away, persist, away = save, lambda: None, current._persist, current.away
        try:
            current.finishing()  # the next job says how it ended
            current.persist()
        finally:
            current.remote.clock, current._persist, current.away = clock, persist, away
            current.local.finished = False
        assert failures == [0] and side.bodies() == before
    finally:
        current.release()
