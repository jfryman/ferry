"""Ownership surrounds every database connection, including constructor migrations and audit reads."""
import fcntl
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from test_stop import until


# Real CLI constructors and serve loop, with only external dependencies replaced. The connection
# subclass keeps strong references so garbage collection cannot hide a leaked open connection.
CRASH_WAL = (
    "import os, sqlite3, sys; db=sqlite3.connect(sys.argv[1]); "
    "db.execute('PRAGMA journal_mode=WAL'); db.execute('PRAGMA wal_autocheckpoint=0'); "
    "db.execute('CREATE TABLE upgrade_probe (value TEXT)'); "
    "db.execute(\"INSERT INTO upgrade_probe VALUES ('retained')\"); db.commit(); os._exit(0)"
)


HOLDER = r'''
import fcntl, sys, time
from pathlib import Path
root = Path(sys.argv[1])
with (root / "state.db.owner").open("a") as owner:
    fcntl.flock(owner, fcntl.LOCK_EX)
    (root / "owner-ready").touch()
    while not (root / "owner-release").exists():
        time.sleep(.02)
'''


CHILD = r'''
import json, os, sqlite3, sys
from pathlib import Path
from unittest.mock import Mock
from ferry import audit, cli, github_app
from ferry.service import serve
from ferry.workspace import Workspace

root, kind, port = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
connections = []
connect = sqlite3.connect
class Tracked(sqlite3.Connection):
    pass
def tracked(*args, **kwargs):
    with (root / "connections").open("a") as log:
        log.write(str(args[0]) + "\n")
    kwargs["factory"] = Tracked
    db = connect(*args, **kwargs)
    connections.append(db)
    return db
sqlite3.connect = tracked
list_records = audit.AuditStore.list
def list_wait(self, *args, **kwargs):
    if (root / "busy-audit").exists():
        import time
        (root / "handler-busy").touch()
        while not (root / "handler-release").exists():
            time.sleep(.01)
    return list_records(self, *args, **kwargs)
audit.AuditStore.list = list_wait
cli._openbao = lambda: None
github_app.GitHubApp = Mock(return_value=Mock(bot_login=lambda: "ferry[bot]", installation_id=lambda repo: 1))
cli.GitLabClient = Mock(return_value=Mock(request=lambda *args, **kwargs: {
    "id": 1, "username": "ferry", "path_with_namespace": "example/repo",
    "default_branch": "main", "http_url_to_repo": "https://example.com/repo.git"}))
Workspace.main = lambda self, branch: (root, "0" * 40)
svc = cli.build_service()
if kind == "run-only":
    # Run-only has no audit settings, but it must still defer the operator-run schema.
    assert svc.runs is not None
release = svc.state.release_claim
def release_checked():
    for db in connections:
        try:
            db.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            continue
        raise AssertionError("open connection at ownership release")
    (root / "closed-before-release").touch()
    release()
    attempts = len(connections)
    for read in (svc.state.jobs, lambda: svc.locks.get("example"), svc.runs.db):
        try:
            read()
        except RuntimeError:
            continue
        raise AssertionError("database access allowed after release")
    assert len(connections) == attempts
    (root / "released").touch()
svc.state.release_claim = release_checked
if os.environ.get("TEST_FAIL_THREAD"):
    import threading
    start_thread = threading.Thread.start
    def start(self):
        global failed
        # "NAME": only that thread. "NAME+": that one and every later one, as when the limit is reached.
        name = os.environ["TEST_FAIL_THREAD"]
        failed = failed or self.name == name.rstrip("+")
        if self.name == name or (failed and name.endswith("+")):
            raise RuntimeError("can't start new thread")
        start_thread(self)
    failed = False
    threading.Thread.start = start
if os.environ.get("TEST_LIVE_RUN"):
    from ferry.sanitize import Redactor
    def begin(stop):
        svc.live.heartbeat = 1.0
        svc.live.start("0" * 26, red=Redactor(), busy_marker="BUSY", classes=[], expect=None, meta={
            "action": "plan", "repo": "example/repo", "change": 1, "inventory": "example", "sha": "0" * 40,
            "user": "operator"})
        (root / "live").touch()
    svc.drift_scheduler = begin
serve(svc, "127.0.0.1", port)
assert (root / "released").exists()
'''


def get(port, path, body=None):
    import urllib.error
    import urllib.request
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body)
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()
    except OSError:
        return 0, "not listening"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize(("kind", "schema"),
                         [(kind, schema) for kind in ("github", "gitlab", "run-only")
                          for schema in ("empty", "old")] + [("github", schema) for schema in
                          ("bad-audit", "bad-url-takeover", "bad-url-initial")])
def test_no_sqlite_connection_until_owner_releases_and_all_close_before_release(tmp_path, kind, schema):
    state, audit = tmp_path / "state.db", tmp_path / "audit.db"
    if schema == "old":
        with closing(sqlite3.connect(state)) as db:
            db.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT,"
                       " pr INTEGER, sha TEXT, user TEXT, inventory TEXT, result TEXT, started REAL, seconds REAL)")
            db.execute("INSERT INTO jobs (action, result) VALUES ('plan', 'running')")
            db.commit()
        subprocess.run([sys.executable, "-c", CRASH_WAL, str(audit)], check=True)
    else:
        state.touch()
        audit.touch()
    if schema == "bad-audit":
        audit.write_bytes(b"not a SQLite database")
    (tmp_path / "ferry.yaml").write_text("inventories:\n  - {name: example, path: inventory}\n")
    (tmp_path / "token").write_text("test-token")
    port, audit_port = free_port(), free_port()
    env = {key: value for key, value in os.environ.items() if not key.startswith("FERRY_")}
    env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
               FERRY_LOCK_DB=str(state), FERRY_WORKDIR=str(tmp_path / "work"),
               FERRY_RUN_OIDC_ISSUER="https://example.com", FERRY_RUN_OIDC_AUDIENCE="ferry",
               FERRY_RUN_ALLOWED_SUBJECTS="operator")
    if kind == "run-only":
        env.update(FERRY_MODE="run-only", FERRY_RUN_REPO_URL="https://example.com/repo.git",
                   FERRY_RUN_REPO_TOKEN_FILE=str(tmp_path / "token"), FERRY_DEFAULT_BRANCH="main",
                   FERRY_OPENBAO_ADDR="https://example.com", FERRY_OPENBAO_JWT_FILE=str(tmp_path / "token"))
    else:
        env.update(FERRY_VCS=kind, FERRY_WEBHOOK_SECRET="test-secret", FERRY_GITHUB_REPO="example/repo",
                   FERRY_GITHUB_APP_ID="1", FERRY_GITHUB_APP_KEY="test-key",
                   FERRY_GITLAB_URL="https://example.com", FERRY_GITLAB_PROJECT="example/repo",
                   FERRY_GITLAB_TOKEN="test-token", FERRY_AUDIT_DB=str(audit),
                   FERRY_AUDIT_URL="https://example.com", FERRY_AUDIT_AUTH="off",
                   FERRY_AUDIT_PORT=str(audit_port if schema == "old" else 0))
    if schema.startswith("bad-url"):
        env["FERRY_AUDIT_URL"] = "invalid-url"
    # A separate process owns the exact inode before the child even constructs the service.
    with (tmp_path / "state.db.owner").open("a") as owner, (tmp_path / "child.log").open("w") as log:
        holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(tmp_path)])
        assert until((tmp_path / "owner-ready").exists)
        paths = [Path(str(path) + suffix) for path in (state, audit) for suffix in ("", "-wal", "-shm")]
        def snapshot():
            return {str(path): (path.read_bytes(), path.stat().st_mtime_ns) if path.exists() else None
                    for path in paths}
        before = snapshot()
        if schema == "bad-url-initial":
            (tmp_path / "owner-release").touch()
            holder.wait(timeout=5)
        process = subprocess.Popen([sys.executable, "-c", CHILD, str(tmp_path), kind, str(port)],
                                   env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            if schema == "bad-url-initial":
                assert process.wait(timeout=10) != 0
                assert (tmp_path / "released").exists(), (tmp_path / "child.log").read_text()
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            assert until(lambda: get(port, "/healthz")[0] == 200), (tmp_path / "child.log").read_text()
            assert not (tmp_path / "connections").exists(), "standby opened SQLite during construction"
            health = json.loads(get(port, "/healthz")[1])
            assert health["standby"] is True and health["queued"] is None
            assert get(port, "/api/version")[0] == 200
            assert get(port, "/jobs")[0] == 503
            metrics = get(port, "/metrics")
            assert metrics[0] == 200 and "ferry_standby 1" in metrics[1]
            assert "ferry_queue_depth " not in metrics[1]
            for route in ("/api/runs", "/api/runs/" + "0" * 32 + "/lease",
                          "/api/runs/" + "0" * 32 + "/finish"):
                assert get(port, route, b"{}")[0] == 503
            if kind != "run-only":
                assert get(port, "/webhook", b"{}")[0] == 503
                listener = audit_port if schema == "old" else port
                for route in ("/runs", "/runs/" + "0" * 26, "/runs/" + "0" * 26 + "/events"):
                    assert get(listener, route)[0] == 503
            assert not (tmp_path / "connections").exists(), "standby opened SQLite"
            assert snapshot() == before, "standby changed database bytes or mtimes"
            if schema == "old":
                holder.kill()  # the kernel drops ownership after SIGKILL, before takeover recovery
            else:
                (tmp_path / "owner-release").touch()
            holder.wait(timeout=5)
            if schema.startswith("bad-"):
                assert process.wait(timeout=10) != 0
                assert (tmp_path / "released").exists(), (tmp_path / "child.log").read_text()
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            assert until(lambda: get(port, "/jobs")[0] == 200), (tmp_path / "child.log").read_text()
            assert json.loads(get(port, "/healthz")[1])["standby"] is False
            if schema == "old" and kind != "run-only":
                assert json.loads(get(port, "/jobs")[1])["jobs"][0]["result"] == "error"
            assert str(state) in (tmp_path / "connections").read_text()
            if kind != "run-only":
                assert str(audit) in (tmp_path / "connections").read_text()
                assert get(listener, "/runs?repo=example/repo")[0] == 200
            with ThreadPoolExecutor(max_workers=1) as requests:
                pending = None
                if kind != "run-only":
                    (tmp_path / "busy-audit").touch()
                    pending = requests.submit(get, listener, "/runs?repo=example/repo")
                    assert until((tmp_path / "handler-busy").exists)
                process.send_signal(signal.SIGTERM)
                if pending is not None:
                    time.sleep(.2)
                    assert not (tmp_path / "closed-before-release").exists()
                    assert process.poll() is None
                    (tmp_path / "handler-release").touch()
                    assert pending.result(timeout=5)[0] == 200
                assert process.wait(timeout=10) == 0, (tmp_path / "child.log").read_text()
            assert (tmp_path / "closed-before-release").exists()
            assert (tmp_path / "released").exists()
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with closing(sqlite3.connect(state)) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
                assert {"ack", "tags", "trace_id"} <= columns
            if kind != "run-only" and schema == "old":
                with closing(sqlite3.connect(audit)) as db:
                    assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
                    assert db.execute("SELECT value FROM upgrade_probe").fetchone() == ("retained",)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            if holder.poll() is None:
                holder.kill()
            holder.wait()


def test_existing_wal_is_recovered_before_switching_to_delete_journal(tmp_path):
    from ferry.audit import AuditStore
    path = tmp_path / "audit.db"
    # A crash leaves a committed WAL without a checkpoint. Keep the sidecars intact for recovery.
    subprocess.run([sys.executable, "-c", CRASH_WAL, str(path)], check=True)
    assert Path(str(path) + "-wal").stat().st_size > 0
    store = AuditStore(path)
    try:
        assert store._db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert store._db.execute("SELECT value FROM upgrade_probe").fetchone() == ("retained",)
        assert store._db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        store._db.close()
    assert not Path(str(path) + "-wal").exists()


@pytest.fixture
def service(tmp_path):
    """Start a GitHub service that owns the state file. Returns (process, port, audit port)."""
    (tmp_path / "ferry.yaml").write_text("inventories:\n  - {name: example, path: inventory}\n")
    started = []

    def run(wait=True, **extra):
        port, audit_port = free_port(), free_port()
        env = {key: value for key, value in os.environ.items() if not key.startswith("FERRY_")}
        env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"), FERRY_VCS="github",
                   FERRY_LOCK_DB=str(tmp_path / "state.db"), FERRY_WORKDIR=str(tmp_path / "work"),
                   FERRY_WEBHOOK_SECRET="test-secret", FERRY_GITHUB_REPO="example/repo", FERRY_GITHUB_APP_ID="1",
                   FERRY_GITHUB_APP_KEY="test-key", FERRY_AUDIT_DB=str(tmp_path / "audit.db"),
                   FERRY_AUDIT_URL="https://example.com", FERRY_AUDIT_AUTH="off", FERRY_AUDIT_PORT=str(audit_port),
                   FERRY_RUN_OIDC_ISSUER="https://example.com", FERRY_RUN_OIDC_AUDIENCE="ferry",
                   FERRY_RUN_ALLOWED_SUBJECTS="operator", **extra)
        log = (tmp_path / "child.log").open("w")
        process = subprocess.Popen([sys.executable, "-c", CHILD, str(tmp_path), "github", str(port)],
                                   env=env, stdout=log, stderr=subprocess.STDOUT)
        started.append((process, log))
        if wait:
            assert until(lambda: get(port, "/jobs")[0] == 200), (tmp_path / "child.log").read_text()
        return process, port, audit_port

    yield run
    for process, log in started:
        if process.poll() is None:
            process.kill()
        process.wait()
        log.close()


def released(tmp_path):
    with (tmp_path / "state.db.owner").open("a") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises while someone holds it
    return (tmp_path / "closed-before-release").exists()


@pytest.mark.parametrize("thread", ["ferry-audit", "ferry-leases", "ferry-worker", "ferry-drift"])
def test_a_thread_that_cannot_start_ends_ferry_and_frees_the_state(tmp_path, service, thread):
    process, _, _ = service(wait=False, TEST_FAIL_THREAD=thread)
    assert process.wait(timeout=15) != 0
    assert released(tmp_path), (tmp_path / "child.log").read_text()


def test_a_takeover_without_free_threads_ends_ferry_and_frees_the_state(tmp_path, service):
    """The scheduler can't start and neither can anything after it, so stopping may not need a thread."""
    holder = subprocess.Popen([sys.executable, "-c", HOLDER, str(tmp_path)])
    try:
        assert until((tmp_path / "owner-ready").exists)
        process, port, _ = service(wait=False, TEST_FAIL_THREAD="ferry-drift+")
        assert until(lambda: get(port, "/healthz")[0] == 200), (tmp_path / "child.log").read_text()
    finally:
        holder.kill()
        holder.wait()
    assert process.wait(timeout=15) != 0
    assert released(tmp_path), (tmp_path / "child.log").read_text()


def test_a_request_whose_thread_cannot_start_does_not_break_the_stop(monkeypatch):
    from http.server import BaseHTTPRequestHandler

    from ferry.service import BoundedHTTPServer
    server = BoundedHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler, max_connections=1)
    with monkeypatch.context() as patch, socket.create_connection(server.server_address):
        patch.setattr("threading.Thread.start", lambda self: (_ for _ in ()).throw(RuntimeError("can't start new thread")))
        request, client = server.get_request()
        with pytest.raises(RuntimeError, match="new thread"):
            server.process_request(request, client)
        server.shutdown_request(request)
    assert not server._open, "the request is forgotten"
    assert server._slots.acquire(blocking=False), "its slot is free again"
    server._slots.release()
    server.stop()
    server.finish_requests(1)


@pytest.mark.parametrize("listener", ["main", "audit"])
@pytest.mark.parametrize("client", ["idle", "trickle"])
def test_a_slow_client_does_not_hold_up_a_stop(tmp_path, service, listener, client):
    """Longer than the 5 seconds requests get; the client itself never gives up."""
    process, port, audit_port = service()
    with socket.create_connection(("127.0.0.1", port if listener == "main" else audit_port)) as sock:
        sock.sendall(b"GET /healthz HTTP/1.1\r\nX-Slow: ")
        time.sleep(.3)
        process.send_signal(signal.SIGTERM)
        began = time.monotonic()
        while process.poll() is None and time.monotonic() - began < 14:
            if client == "trickle":
                try:
                    sock.sendall(b"a")
                except OSError:  # disconnected
                    pass
            time.sleep(.1)
        assert process.poll() == 0, "the client held up the stop"
        assert time.monotonic() - began > 4, "requests get their time first"
    assert released(tmp_path)


def test_a_live_page_ends_at_its_next_heartbeat(tmp_path, service):
    process, _, audit_port = service(TEST_LIVE_RUN="1")
    assert until((tmp_path / "live").exists)
    with socket.create_connection(("127.0.0.1", audit_port), timeout=5) as sock:
        sock.sendall(b"GET /runs/" + b"0" * 26 + b"/events HTTP/1.1\r\nHost: x\r\n\r\n")
        assert b"text/event-stream" in sock.recv(4096), (tmp_path / "child.log").read_text()
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 0
    assert released(tmp_path)


def test_a_server_that_never_served_can_be_stopped():
    from http.server import BaseHTTPRequestHandler

    from ferry.service import BoundedHTTPServer
    server = BoundedHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    server.stop()
    server.serve_forever()  # returns at once: it was stopped first
    server.finish_requests(1)
