"""Stopping `ferry serve` (#175), attacked with real processes and real signals: what a stop does to the
running job, to the people waiting in the queue, to operators, and to the ferry that starts next to it."""

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from test_executor import SRC, fake_playbook
from test_service import World, clean_run, sign

from ferry.executor import ExecutorRunner
from ferry.locks import SQLiteLocks, new_lock
from ferry.runner import RunRequest
from ferry.service import Job
from ferry.state import SQLiteState

TESTS = str(Path(__file__).parent)

# A ferry in a process of its own: the fake code host's comments go to comments.json, and every ansible run
# touches `running-N` and then waits for `release`.
FERRY = """
import json, os, sys, time
from pathlib import Path
sys.path[:0] = [%r, %r]
from test_service import World, clean_run
from ferry.service import serve
from ferry.state import SQLiteState
tmp, me, port = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])

class Told(World):
    def _save(self):
        t = tmp / (me + ".tmp"); t.write_text(json.dumps(self.comments)); os.replace(t, tmp / (me + ".json"))
    def _post(self, q, d):
        out = super()._post(q, d); self._save(); return out
    def _edit(self, c, d):
        out = super()._edit(c, d); self._save(); return out

w = Told(tmp / me / "repo", tmp / me / "w", runs=[clean_run() for _ in range(9)])
if (tmp / "comments-before.json").exists():  # the code host remembers what another ferry posted
    for c in json.loads((tmp / "comments-before.json").read_text()):
        w._post("", {"body": c["body"]})
w.closed = (tmp / "closed").exists()
w.svc.state = SQLiteState(tmp / "state.db")
if (tmp / "executor").exists():  # "busy" until the file says "idle"
    import ferry.executor
    w.svc.settings.executor_socket = "/executor.sock"
    ferry.executor.idle_barrier = lambda path: (tmp / "executor").read_text() == "idle"
w.svc.state.saw_head(1, w.sha, w.svc.clock() - 120)
(tmp / (me + ".sha")).write_text(w.sha)
api = w.svc.vcs.client._transport

def held(*a):  # the code host's API hangs while the file is there
    while (tmp / "hang").exists():
        time.sleep(.01)
    return api(*a)

w.svc.vcs.client._transport = held
run, n = w.runner.run, [0]

def slow(req):
    n[0] += 1
    (tmp / f"{me}-running-{n[0]}").touch()
    while not (tmp / "release").exists():
        time.sleep(.01)
    return run(req)

w.runner.run = slow
serve(w.svc, "127.0.0.1", port)
""" % (TESTS, SRC)


def until(cond, seconds=8.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class Ferry:
    def __init__(self, tmp, name="old"):
        from conftest import repo
        self.tmp, self.name, self.n = tmp, name, 0
        (tmp / name / "repo").mkdir(parents=True)
        (getattr(repo, "__wrapped__", None) or repo._get_wrapped_function())(tmp / name / "repo")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.log = open(tmp / f"{name}.log", "w")
        self.proc = subprocess.Popen([sys.executable, "-c", FERRY, str(tmp), name, str(self.port)],
                                     stdout=self.log, stderr=subprocess.STDOUT)
        assert until(lambda: self.get("/healthz")[0] == 200), self.logs()

    def logs(self):
        return (self.tmp / f"{self.name}.log").read_text()[-3000:]

    def http(self, req):
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode().strip()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode().strip()
        except OSError:
            return 0, "nobody answers"

    def get(self, path):
        return self.http(f"http://127.0.0.1:{self.port}{path}")

    def post(self, path, body, **headers):
        return self.http(urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=body, headers=headers))

    def say(self, command, user="james", key=None):
        self.n += 1
        at = "2027-01-15T08:00:00Z"
        cid = key or self.port * 1000 + self.n
        body = json.dumps({"action": "created", "repository": {"full_name": "acme/ansible"},
                           "issue": {"number": 1, "pull_request": {}},
                           "comment": {"id": cid, "user": {"login": user}, "body": command,
                                       "created_at": at, "updated_at": at}}).encode()
        return self.post("/webhook", body, **{"X-GitHub-Event": "issue_comment", "X-GitHub-Delivery": f"d{cid}",
                                              "X-Hub-Signature-256": sign(body)})

    @property
    def said(self):
        p = self.tmp / f"{self.name}.json"
        return [c["body"] for c in json.loads(p.read_text())] if p.exists() else []

    def running(self, n=1):
        return (self.tmp / f"{self.name}-running-{n}").exists()

    def term(self):
        self.proc.send_signal(signal.SIGTERM)

    def release(self):
        (self.tmp / "release").touch()


@pytest.fixture
def start(tmp_path):
    ferries = []

    def make(name="old"):
        ferries.append(Ferry(tmp_path, name))
        return ferries[-1]

    yield make
    for f in ferries:
        f.proc.kill()
        f.proc.wait()
        f.log.close()


def busy(f):
    """One plan on the hosts, one other job in the queue."""
    assert f.say("/ferry plan") == (202, "received"), f.logs()
    assert until(f.running), f.logs()
    assert f.say("/ferry apply") == (202, "received")
    assert until(lambda: len(f.said) == 2), f.logs()  # its ack: it is in the queue


# ---- the people waiting ---------------------------------------------------------------------------

def test_whoever_waits_in_the_queue_is_told_at_once(start):
    f = start()
    busy(f)
    f.term()
    assert until(lambda: "Nothing ran" in f.said[1]), f.said  # while the first plan is still on the hosts
    assert f.proc.poll() is None and "`/ferry apply`" in f.said[1]
    f.release()
    assert f.proc.wait(10) == 0 and "plan is clean" in f.said[0]
    assert not f.running(2)
    jobs = {j["action"]: j["result"] for j in SQLiteState(f.tmp / "state.db").jobs(9)}
    assert jobs == {"plan": "ok", "apply": "error"}


def test_a_person_sharing_the_last_plan_is_told_when_it_did_not_cover_them(tmp_path, repo):
    w = World(repo, tmp_path / "w", runs=(clean_run(),))
    w.svc.settings.switch_dir = str(tmp_path / "switch")
    (tmp_path / "switch").mkdir()
    w.deliver("pull_request", w.pr_event())
    w.deliver("issue_comment", w.comment_event("/ferry plan"))
    (tmp_path / "switch/disable-autoplan").write_text("")
    w.svc.stopping.set()  # the plan they share is the active job
    w.drain()
    assert "stopping" in w.comments[-1]["body"] and "again" in w.comments[-1]["body"]


# ---- everyone else during the wait -----------------------------------------------------------------

def test_operators_and_pages_are_served_and_webhooks_refused_during_the_wait(start):
    f = start()
    busy(f)
    f.term()
    time.sleep(1.0)
    assert f.get("/healthz")[0] == 200 and f.get("/jobs")[0] == 200
    # `ferry run` stops its playbook when one lease renewal fails: the route must still answer.
    assert f.post(f"/api/runs/{'0' * 32}/lease", b"{}")[0] == 404  # (runs are off in this ferry: its own answer)
    assert f.say("/ferry plan", key=77) == (503, "ferry is stopping, try again later")
    f.release()
    assert f.proc.wait(10) == 0
    again = start("new")
    assert again.say("/ferry plan", key=77)[0] == 202 and "duplicate" not in again.logs()  # a redelivery counts


def test_schedules_add_nothing_while_stopping(tmp_path, repo):
    w = World(repo, tmp_path / "w")
    w.svc.stopping.set()
    assert w.svc._enqueue(Job("drift"))[0] == 503 and w.svc.jobs.empty()


# ---- signals ---------------------------------------------------------------------------------------

def test_an_idle_ferry_stops_quickly(start):
    f = start()
    f.term()
    assert f.proc.wait(5) == 0


def test_a_second_sigterm_changes_nothing(start):
    f = start()
    busy(f)
    f.term()
    time.sleep(0.5)
    f.term(), f.term()
    time.sleep(0.5)
    assert f.proc.poll() is None
    f.release()
    assert f.proc.wait(10) == 0 and "plan is clean" in f.said[0]


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM])
def test_an_answered_webhook_outlives_the_process(start, monkeypatch, sig):
    """#93: answered while the code host's API hangs, and then ferry ends. The next one does what was asked, once."""
    for who in ("AUTHOR", "COMMITTER"):  # both ferries see the same head
        monkeypatch.setenv(f"GIT_{who}_DATE", "2027-01-15T07:00:00Z")
    for name, value in (("COUNT", "1"), ("KEY_0", "commit.gpgsign"), ("VALUE_0", "false")):  # a signature has a time
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)
    f = start()
    (f.tmp / "hang").touch()
    began = time.monotonic()
    assert f.say("/ferry plan", key=77) == (202, "received") and time.monotonic() - began < 1
    f.proc.send_signal(sig)
    if sig == signal.SIGTERM:
        time.sleep(0.5)
        assert f.proc.poll() is None  # the call that hangs is waited for, as any other
    (f.tmp / "hang").unlink()
    f.proc.wait(10)
    assert f.said == []
    f.release()
    new = start("new")
    assert until(lambda: any("plan is clean" in b for b in new.said)), (new.said, new.logs())
    assert len(new.said) == 1 and new.say("/ferry plan", key=77)[0] == 200  # a duplicate


def test_a_job_that_hangs_is_killed_with_ferry_and_the_next_one_says_so(start):
    f = start()
    busy(f)
    f.term()
    time.sleep(0.5)
    assert f.proc.poll() is None
    f.proc.kill()  # the end of the grace period
    f.proc.wait()
    (f.tmp / "comments-before.json").write_text((f.tmp / "old.json").read_text())
    new = start("new")
    assert until(lambda: "may have stopped part-way" in new.said[0]), new.said
    assert "Nothing ran" in new.said[1]


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM])
def test_the_unlock_of_a_closed_change_outlives_the_process(start, sig):
    """#196: closed while another job runs. The next ferry frees the lock, once that job is over in the executor."""
    f = start()
    busy(f)
    sha = (f.tmp / "old.sha").read_text()
    body = json.dumps({"action": "closed", "repository": {"full_name": "acme/ansible"}, "sender": {"login": "pip"},
                       "pull_request": {"number": 1, "user": {"login": "pip"}, "updated_at": "2027-01-15T08:00:00Z",
                                        "head": {"sha": sha}}}).encode()
    assert f.post("/webhook", body, **{"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "closed",
                                       "X-Hub-Signature-256": sign(body)}) == (202, "received")
    f.proc.send_signal(sig)
    f.release()
    f.proc.wait(10)
    (f.tmp / "closed").touch()
    (f.tmp / "new/w/state").mkdir(parents=True)
    locks = SQLiteLocks(f.tmp / "new/w/state/locks.db")  # each ferry of these tests has a locks file of its own
    locks.try_acquire(new_lock("homelab", 1, sha, "pip"))
    locks.try_acquire(new_lock("prod", 2, sha, "pip"))
    (f.tmp / "executor").write_text("busy")
    new = start("new")
    time.sleep(1.5)
    assert locks.get("homelab").holder == 1
    (f.tmp / "executor").write_text("idle")
    assert until(lambda: locks.get("homelab") is None), new.logs()
    assert locks.get("prod").holder == 2


# ---- old and new side by side ----------------------------------------------------------------------

def test_a_new_ferry_waits_for_the_old_ones_job(start):
    """A rolling update: the new container is up while the old one still finishes its job."""
    old = start()
    busy(old)
    (old.tmp / "comments-before.json").write_text((old.tmp / "old.json").read_text())
    new = start("new")
    time.sleep(1.5)
    rows = {r["id"]: r["result"] for r in SQLiteState(old.tmp / "state.db").unfinished_jobs()}
    assert rows.get(1) == "running", rows  # not "interrupted": it is on the hosts right now
    assert not any("part-way" in s for s in new.said)
    command = "/ferry plan --sha " + (new.tmp / "new.sha").read_text()[:12]
    assert new.say(command, key=77)[0] == 503
    time.sleep(1.5)
    assert not new.running()
    old.term()
    old.release()
    assert old.proc.wait(10) == 0
    assert until(lambda: new.say(command, key=77) == (202, "received"))
    assert until(new.running), new.logs()


def test_a_new_ferry_keeps_the_old_ones_drift_lock(tmp_path, repo, monkeypatch):
    (repo / "old").mkdir()
    old, new = SQLiteState(tmp_path / "s.db"), SQLiteState(tmp_path / "s.db")
    assert old.claim() and not new.claim()
    w = World(repo, tmp_path / "w")
    w.svc.state = new
    w.svc.settings.executor_socket = "/its/own/executor.sock"
    monkeypatch.setattr("ferry.executor.idle_barrier", lambda path: True)
    w.locks.try_acquire(new_lock("homelab", "drift", "0" * 40, "schedule"))
    w.svc.recover_drift()
    assert w.locks.get("homelab").holder == "drift"
    old.release_claim()
    assert new.claim()
    w.svc.recover_drift()
    assert w.locks.get("homelab") is None


# ---- the executor gets the same signal -------------------------------------------------------------

def test_the_executor_finishes_its_playbook_on_sigterm(tmp_path, capsys):
    """In a Kubernetes pod every container gets SIGTERM at the same moment."""
    work = tmp_path / "work"
    work.mkdir()
    sock = str(tmp_path / "executor.sock")
    pb = fake_playbook(tmp_path / "ansible-playbook", f"""
import pathlib, time
pathlib.Path({str(tmp_path / 'started')!r}).touch()
time.sleep(1.5)
print("LAST TASK DONE")
""")
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": SRC, "HOME": str(tmp_path), "FERRY_EXECUTOR_SOCKET": sock,
           "FERRY_WORKDIR": str(work), "FERRY_EXECUTOR_ANSIBLE_PLAYBOOK": pb}
    code = ("from ferry.executor import Executor; from ferry import cli; "
            "Executor.check_separation = staticmethod(lambda paths: []); cli.run_executor()")
    with subprocess.Popen([sys.executable, "-c", code], env=env) as proc:
        try:
            assert until(lambda: os.path.exists(sock))
            import threading
            out = {}
            t = threading.Thread(target=lambda: out.update(res=ExecutorRunner(sock, work, "BUSY").run(
                RunRequest("site.yml", "inventories/homelab", check=False))))
            t.start()
            assert until((tmp_path / "started").exists)
            proc.send_signal(signal.SIGTERM)
            t.join(10)
            assert "LAST TASK DONE" in capsys.readouterr().out
            assert proc.wait(5) == 0
        finally:
            if proc.poll() is None:
                proc.kill()


def test_lock_error_never_grants_ownership(tmp_path, monkeypatch):
    import fcntl

    state = SQLiteState(tmp_path / "s.db")
    def fail(*args):
        raise OSError("locking unavailable")

    monkeypatch.setattr(fcntl, "flock", fail)
    for _ in range(2):
        with pytest.raises(OSError, match="locking unavailable"):
            state.claim()


def test_standby_does_not_publish_jobs_for_another_owner_to_recover(start):
    old = start()
    busy(old)
    new = start("new")
    state = SQLiteState(old.tmp / "state.db")
    before = state.unfinished_jobs()
    assert new.say("/ferry plan", key=321)[0] == 503
    assert state.unfinished_jobs() == before
