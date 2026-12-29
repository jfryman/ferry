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
from test_s3serve_audit import AuditS3, configure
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
def test_a_former_owners_scheduled_lock_ends_with_the_job_limit(kind, repo, tmp_path_factory, holder):  # noqa: F811
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("world"))
    svc, start = side.svc, side.svc.clock()
    now = [start]
    svc.clock = lambda: now[0]
    svc.settings.job_timeout_minutes = 10
    try:
        svc.locks.release_all(1)
        # Taken long ago: what counts is that the former owner could still start a run until its lease was over.
        assert svc.locks.try_acquire(Lock("homelab", holder, side.w.sha, "schedule", start - 9999)) is None
        svc._former_locks = None
        svc.recover_drift()
        assert svc.locks.held(holder) == ["homelab"]  # it may still run on the other node
        now[0] = start + 10 * 60 + 299
        svc.recover_drift()
        assert svc.locks.held(holder) == ["homelab"]
        now[0] += 1
        svc.recover_drift()
        assert svc.locks.held(holder) == []
        # This copy's own run, however long: never taken away by its own recovery.
        assert svc.locks.try_acquire(Lock("homelab", holder, side.w.sha, "schedule", start - 9999)) is None
        now[0] += 9999
        svc.recover_drift()
        assert svc.locks.held(holder) == ["homelab"]
    finally:
        svc.clock = lambda: start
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
