"""Admission recovery must not reinterpret this ferry's own running job as legacy work."""
import threading

from ferry.service import Job
from test_inventory_blocks import world


def test_running_save_tracks_apply_before_other_thread_recovers(world, monkeypatch):
    saved = threading.Event()
    resume = threading.Event()
    errors = []
    original = world.svc.state.update_job

    def update(job_id, fields):
        original(job_id, fields)
        if fields.get("result") == "running":
            saved.set()
            assert resume.wait(5)

    monkeypatch.setattr(world.svc.state, "update_job", update)
    job = Job("apply", 1, world.sha, "example-user", None, "tracking-test")

    def start():
        try:
            world.svc._start_ack(job)
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=start)
    worker.start()
    try:
        assert saved.wait(5)
        world.svc.inventory_blocks.recover()
        assert world.svc.state.blocks() == []
        [row] = world.svc.state.unfinished_jobs()
        assert row["apply_tracked"] is True
    finally:
        resume.set()
        worker.join(5)
    assert not worker.is_alive()
    assert errors == []


def test_late_recovery_never_scans_legacy_jobs(world):
    # Initial recovery is separate from calls made by operator admission or release threads.
    world.svc.inventory_blocks.recover(startup=True)
    job = world.svc.state.open_job(dict(action="apply", inventory="homelab",
                                       pr=1, sha=world.sha, started=1))
    world.svc.state.update_job(job, {"result": "running"})
    world.svc.inventory_blocks.recover()
    assert world.svc.state.blocks() == []


def test_startup_still_quarantines_legacy_apply(world):
    job = world.svc.state.open_job(dict(action="apply", inventory="homelab",
                                      pr=1, sha=world.sha, started=1))
    world.svc.state.update_job(job, {"result": "running"})
    world.svc.inventory_blocks.recover(startup=True)
    [row] = world.svc.state.blocks()
    assert row["run_id"] == f"legacy-job-{job}-homelab"
