"""SIGTERM while one job runs and a second fills the queue."""
import signal
import subprocess
import sys
import time


def test_term_finishes_only_the_active_job(tmp_path):
    code = """
from ferry.service import Service, serve
from types import SimpleNamespace
from pathlib import Path
import queue, threading, time
class Stub:
    settings = SimpleNamespace(mode="webhook", request_timeout_seconds=10, max_connections=2, repo="demo", max_body_bytes=1024, audit_db=None, audit_url=None, audit_port=0)
    audit = live = runs = None
    _left, _left_unread = (), False
    _unread = _unclosed = ()
    _pages_left = False
    jobs = queue.Queue(1)
    worker, _work = Service.worker, Service._work
    _intake_lock = Service._intake_lock
    _intake = threading.local()
    stopping, _enqueue_mutex = threading.Event(), threading.Lock()
    state = SimpleNamespace(claim=lambda: True, release_claim=lambda: None)
    inventory_blocks = SimpleNamespace(recover=lambda **_: None)
    clock = staticmethod(time.time)
    _reread_at = _reclose_at = float('inf')
    def tell_waiting(self): pass
    def open_stores(self): pass
    def recover_acks(self): pass
    recover_unlocks = recover_acks
    def recover_drift(self): pass
    def drift_scheduler(self, stop): pass
    catchup_scheduler = drift_scheduler
    def run_job(self, job):
        if job == 1:
            self.jobs.put(2)
            time.sleep(.2)
            Path("ready").touch()
            while not Path("release").exists():
                time.sleep(.01)
        Path(str(job)).touch()
svc = Stub()
svc.jobs.put(1)
serve(svc, "127.0.0.1", 0)
"""
    with subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path) as proc:
        try:
            for _ in range(500):
                if proc.poll() is not None:
                    break
                if (tmp_path / "ready").exists():
                    break
                time.sleep(.01)
            assert (tmp_path / "ready").exists()
            proc.send_signal(signal.SIGTERM)
            time.sleep(.7)
            assert proc.poll() is None
            (tmp_path / "release").touch()
            assert proc.wait(timeout=5) == 0
            assert (tmp_path / "1").exists() and not (tmp_path / "2").exists()
        finally:
            if proc.poll() is None:
                proc.kill()
