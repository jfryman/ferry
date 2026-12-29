"""`ferry s3-import` and `ferry s3-export`: what goes along, what is refused, and that never two can start.

The state files are real, the bucket is the atomic model of test_s3state. The kill test ends the process
(`os._exit`, no `finally`) at every line of the module in turn, then looks at both sides and runs the command
again. Only the functions that do nothing but read are left out."""
import fcntl
import os
import pickle
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest
from test_catchup import applied, plan_with_deferred
from test_restart import Restartable
from test_s3state import Clock, FakeS3
from test_service import NOW

from ferry import cli, s3move
from ferry.locks import SQLiteLocks, new_lock
from ferry.s3move import MoveError, export_state, import_state
from ferry.s3serve import PrefixedStore, stores
from ferry.s3state import S3State, _decode, _encode
from ferry.s3store import StoreError
from ferry.service import serve
from ferry.state import MOVED, SQLiteState, StateMoved

WHERE = "https://s3.example.com/state"
PLAIN = b'<VersioningConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/"/>'


class Bucket(FakeS3):
    """The model, plus what the bucket says about versions, kept on disk so that it outlives a killed process."""
    def __init__(self, file=None):
        super().__init__()
        self.versioning, self.status, self.file = PLAIN, 200, file

    def _read(self, key, query=None):
        assert (key, query) == ("", {"versioning": ""})
        if self.away:
            raise StoreError("unavailable")
        return self.status, {}, self.versioning

    def _send(self, save):
        try:
            return super()._send(save)
        finally:
            if self.file:
                self.file.write_bytes(pickle.dumps((self.objects, self.ids)))

    def load(self):
        if self.file.exists():
            self.objects, self.ids = pickle.loads(self.file.read_bytes())
        return self


def remote(bucket, clock=None):
    return S3State(bucket, clock=clock or Clock())


def filled(path):
    """A state with something in every table, and job numbers ahead of the rows."""
    state, locks = SQLiteState(path, job_history=2), SQLiteLocks(path)
    for n in range(5):
        state.record_job(dict(action="plan", pr=1, sha="a" * 40, user="alice", result="ok", started=n, seconds=1))
    state.first_sight(["delivery-1", "comment-1"], NOW)
    state.saw_head(1, "a" * 40, NOW)
    state.saw_pusher(1, "bob", NOW)
    state.defer_put(dict(inventory="homelab", host="printer-1", pr=1, sha="a" * 40, reasons=["printing"]))
    state.applied_put("homelab", {"history": [dict(sha="a" * 40, pr=1, at=NOW)]})
    state.safety_put("plan_hosts", "homelab:1", dict(inventory="homelab", sha="a" * 40, pr=1, hosts=["ntp-1"]))
    state.safety_put("block", "run1", dict(run_id="run1", inventory="prod"))
    locks.try_acquire(new_lock("homelab", 1, "a" * 40, "alice"))
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        db.commit()


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "state" / "locks.db"
    filled(path)
    return path


def picture(path):
    with closing(sqlite3.connect(path)) as db:
        return s3move._tables(db)


def in_bucket(bucket):
    with s3move._open_picture(_decode(bucket.objects["state"].body)[1]) as db:
        return s3move._tables(db)


def sql(path, *statement):
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        return db.execute(*statement).fetchall()


def file_starts(path):
    """Whether any ferry could work on this file, also one that knows nothing of moves."""
    try:
        return bool(sql(path, "SELECT count(*) FROM locks")) if path.exists() else False
    except sqlite3.DatabaseError:
        return False


def bucket_starts(bucket):
    copy, clock = Bucket(), Clock()
    copy.objects, copy.ids = dict(bucket.objects), dict(bucket.ids)
    owner = remote(copy, clock)
    try:
        for _ in range(2):
            if owner.acquire(lambda: sqlite3.connect(":memory:")):
                return True
            clock.now += 61
    except RuntimeError:
        pass
    return False


def forward(path, bucket, **kw):
    lines = []
    import_state(path, remote(bucket), WHERE, out=lines.append, now=lambda: NOW, **kw)
    return "\n".join(lines)


def back(path, bucket, clock=None, **kw):
    lines, clock = [], clock or Clock()

    def sleep(seconds):
        clock.now += seconds
    export_state(path, remote(bucket, clock), WHERE, out=lines.append, now=lambda: NOW,
                 **{"sleep": sleep, **kw})
    return "\n".join(lines)


def the(path, kind):
    [found] = path.parent.glob(f"{path.name}.{kind}-*")
    return found


# ---- there and back ------------------------------------------------------------------------------

def test_there_and_back_nothing_is_lost(path):
    before, bucket = picture(path), Bucket()
    said = forward(path, bucket)
    assert in_bucket(bucket) == before and "sqlite_sequence" in before
    assert not file_starts(path) and bucket_starts(bucket)
    for name, count in dict(locks=1, jobs=2, deferred=1, applied=1, deliveries=2, heads=1, pushers=1,
                            inventory_safety=2).items():
        assert [name, str(count)] in [line.split()[:2] for line in said.splitlines()], said
    assert "last number 5" in said
    assert picture(the(path, "before-s3")) == before
    said = back(path, bucket)
    assert picture(path) == before and "last number 5" in said and "1 inventory block" in said
    assert file_starts(path) and not bucket_starts(bucket)
    assert SQLiteState(path).record_job(dict(action="plan")) == 6
    assert [row[0] for row in sql(path, "SELECT way FROM ferry_moves ORDER BY rowid")] == ["into S3", "out of S3"]
    assert not list(path.parent.glob("*.from-s3-*")) and not list(path.parent.glob("*.marker"))


def test_a_second_run_of_each_says_that_it_is_done(path):
    bucket = Bucket()
    forward(path, bucket)
    writes = len(bucket.writes)
    assert "already" in forward(path, bucket)
    back(path, bucket)
    writes = len(bucket.writes)
    SQLiteState(path).saw_head(2, "b" * 40, NOW)  # ferry works on the file again
    assert "already" in back(path, bucket)
    assert len(bucket.writes) == writes and sql(path, "SELECT count(*) FROM heads") == [(2,)]


def test_a_third_move_needs_another_place(path):
    bucket = Bucket()
    forward(path, bucket)
    back(path, bucket)
    with pytest.raises(MoveError, match="has a `lease` or a `state` already"):
        forward(path, bucket)
    assert file_starts(path)
    forward(path, PrefixedStore(bucket, "second"))
    assert bucket_starts_at(bucket, "second")


def bucket_starts_at(bucket, prefix):
    return remote(PrefixedStore(bucket, prefix)).acquire(lambda: sqlite3.connect(":memory:"))


def test_back_into_a_new_place(path, tmp_path):
    bucket = Bucket()
    before = picture(path)
    forward(path, bucket)
    other = tmp_path / "elsewhere" / "state.db"
    with pytest.raises(MoveError, match="doesn't exist"):
        back(other, bucket)
    other.parent.mkdir()
    back(other, bucket)
    assert picture(other) == before and not file_starts(path)


def test_a_state_in_wal_mode_moves_with_its_last_changes(path):
    code = ("import os, sqlite3, sys; db=sqlite3.connect(sys.argv[1]); db.execute('PRAGMA journal_mode=WAL');"
            "db.execute('PRAGMA wal_autocheckpoint=0'); db.execute('DELETE FROM pushers'); db.commit(); os._exit(0)")
    subprocess.run([sys.executable, "-c", code, str(path)], check=True)
    assert Path(f"{path}-wal").stat().st_size
    bucket = Bucket()
    forward(path, bucket)
    assert in_bucket(bucket)["pushers"][0] == 0


# ---- refusals into S3 ----------------------------------------------------------------------------

def refused(path, bucket, match, **kw):
    before = path.read_bytes() if path.exists() else None
    with pytest.raises(MoveError, match=match) as error:
        forward(path, bucket, **kw)
    assert (path.read_bytes() if path.exists() else None) == before
    assert not list(path.parent.glob("*.before-s3-*")) and not list(path.parent.glob("*.marker"))
    return str(error.value)


@pytest.mark.parametrize("key", ["lease", "state"])
def test_a_bucket_with_either_object_is_refused(path, key):
    bucket = Bucket()
    bucket.create(key, b"anything")
    refused(path, bucket, "already")


@pytest.mark.parametrize("answer,match", [
    (b"<VersioningConfiguration><Status>Enabled</Status></VersioningConfiguration>", r"has versioning \(Enabled\)"),
    (PLAIN.replace(b"/>", b"><Status>Suspended</Status></VersioningConfiguration>"), r"versioning \(Suspended\)"),
    (b"<Error/>", "can't read whether"), (b"", "can't read whether"), (403, "HTTP 403"),
])
def test_a_bucket_with_versions_or_without_an_answer_is_refused(path, answer, match):
    bucket = Bucket()
    bucket.modern_versions = True  # its probe passes: only the question about versions finds out
    if isinstance(answer, int):
        bucket.status = answer
    else:
        bucket.versioning = answer
    refused(path, bucket, match)
    assert not bucket.writes


def test_an_unreachable_or_unproven_store_is_refused(path):
    bucket = Bucket()
    bucket.away = True
    refused(path, bucket, "can't read whether")
    bucket.away, bucket.ignore_conditions = False, True
    refused(path, bucket, "probe failed")


@pytest.mark.parametrize("work,match", [
    (lambda s: s.open_job(dict(action="plan")), "plan job 6 is queued"),
    (lambda s: s.update_job(s.open_job(dict(action="apply")), {"result": "running"}), "apply job 6 is running"),
    (lambda s: s.safety_put("running", "run9", dict(run_id="run9")), "apply run9 isn't finished"),
    (lambda s: sql(s.path, "INSERT INTO runs VALUES ('run7', '{}')"), "operator run run7"),
])
def test_unfinished_work_is_refused(path, work, match):
    work(SQLiteState(path))
    assert "settle" in refused(path, Bucket(), match)


def test_a_damaged_foreign_or_missing_file_is_refused(path, tmp_path):
    raw = path.read_bytes()
    size = int.from_bytes(raw[16:18], "big")
    path.write_bytes(raw[:size * 2] + b"\xff" * size + raw[size * 3:])
    refused(path, Bucket(), "damaged")
    path.write_bytes(b"no database at all" * 50)
    refused(path, Bucket(), "damaged or no ferry state")
    path.unlink()
    refused(path, Bucket(), "doesn't exist")
    sqlite3.connect(path).close()
    path.touch()
    refused(path, Bucket(), "no state of ferry")


def test_a_ferry_that_holds_the_file_is_seen(path):
    owner = SQLiteState(path, deferred=True)
    assert owner.claim()
    refused(path, Bucket(), "a ferry works on")
    owner.release_claim()
    forward(path, Bucket())


@pytest.mark.parametrize("name", ["disable-apply", "disable-autoplan"])
def test_a_freeze_beside_the_file_doesnt_end_with_the_move(path, name):
    (path.parent / name).write_text("until Monday\n")
    refused(path, Bucket(), name)
    bucket = Bucket()
    forward(path, bucket, switch_dir=str(path.parent))
    other = path.parent / "new"
    other.mkdir()
    assert f"careful: {name}" in back(other / "locks.db", bucket, switch_dir=str(path.parent))


def test_a_place_without_a_swap_is_refused_unchanged(path, monkeypatch):
    def no(*a):
        raise OSError(16, "Device or resource busy")
    monkeypatch.setattr(s3move.os, "replace", no)
    refused(path, Bucket(), "not a single mounted file")
    monkeypatch.undo()
    monkeypatch.setattr(s3move.os, "link", no)
    refused(path, Bucket(), "hard links")


# ---- a process that ignores the owner lock -------------------------------------------------------

OLD = r"""
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=float(sys.argv[2]), isolation_level=None)
db.execute("SELECT * FROM locks").fetchall()
print("open", flush=True)
for line in sys.stdin:
    try:
        if line.strip() == "new":
            db = sqlite3.connect(sys.argv[1], timeout=1, isolation_level=None)
        print("ok", db.execute("BEGIN EXCLUSIVE" if line.strip() == "hold" else
              "INSERT INTO locks VALUES ('late', 7, 'x', 'y', 1)").fetchall(), flush=True)
    except sqlite3.Error as error:
        print(error, flush=True)
"""


@pytest.fixture
def old(path):
    """A ferry without the owner lock (before 0.18), with the file open."""
    child = subprocess.Popen([sys.executable, "-c", OLD, str(path), "1"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    child.stdout.readline()

    def ask(what):
        child.stdin.write(what + "\n")
        child.stdin.flush()
        return child.stdout.readline().strip()
    yield ask
    child.stdin.close()
    child.wait()


def test_an_open_file_and_a_held_lock_are_seen(path, old, monkeypatch):
    refused(path, Bucket(), r"process \d+ has .* open")
    monkeypatch.setattr(s3move, "_open_elsewhere", lambda paths: [])
    monkeypatch.setattr(s3move, "BUSY_SECONDS", .1)
    assert old("hold") == "ok []"
    refused(path, Bucket(), "a program works on")


def test_a_ferry_is_also_seen_by_its_audit_file(path, tmp_path):
    audit = tmp_path / "audit.db"
    child = subprocess.Popen([sys.executable, "-c", "import sys; f = open(sys.argv[1], 'w'); print(flush=True); input()",
                              str(audit)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    child.stdout.readline()
    refused(path, Bucket(), r"process \d+ has .*audit.db open", audit_db=str(audit))
    child.communicate(b"\n")
    forward(path, Bucket(), audit_db=str(audit))


def test_an_old_process_nobody_saw_can_change_nothing_any_more(path, old, monkeypatch):
    monkeypatch.setattr(s3move, "_open_elsewhere", lambda paths: [])  # another container
    before, bucket = picture(path), Bucket()
    forward(path, bucket)
    assert "readonly" in old("write")
    assert "not a database" in old("new")
    assert picture(the(path, "before-s3")) == before == in_bucket(bucket)


def test_a_write_into_the_old_copy_stops_the_move_before_s3_can_start(path):
    bucket = Bucket()
    write = bucket._send

    def send(save):
        result = write(save)
        if save.key == "state":
            sql(the(path, "before-s3"), "DELETE FROM locks")
        return result
    bucket._send = send
    with pytest.raises(MoveError, match="still writes to it.* differs from the original in: locks"):
        forward(path, bucket)
    assert not file_starts(path) and not bucket_starts(bucket)


def test_no_other_program_reads_or_writes_from_the_check_to_the_swap(path, monkeypatch):
    seen = []

    def meanwhile(real):
        def call(*args):
            with closing(sqlite3.connect(path, timeout=0)) as other:
                for statement in ("SELECT * FROM locks", "DELETE FROM locks"):
                    with pytest.raises(sqlite3.OperationalError, match="locked"):
                        other.execute(statement).fetchall()
                    seen.append(statement)
            return real(*args)
        return call
    monkeypatch.setattr(s3move, "_check_whole", (lambda real: lambda db, where: (
        meanwhile(real) if where == str(path) else real)(db, where))(s3move._check_whole))
    forward(path, Bucket())
    assert len(seen) == 2


@pytest.mark.parametrize("way", ["in", "back"])
def test_a_copy_that_lost_a_row_is_never_started(path, monkeypatch, way):
    bucket, real = Bucket(), s3move._note_move
    if way == "back":
        forward(path, bucket)

    def lose(db, *args):
        real(db, *args)
        db.execute("DELETE FROM deferred")
    monkeypatch.setattr(s3move, "_note_move", lose)
    what = "what S3 gives back" if way == "in" else "the file"
    with pytest.raises(MoveError, match=f"^{what} differs from the original in: deferred"):
        (forward if way == "in" else back)(path, bucket)
    assert not file_starts(path) and bucket_starts(bucket) is (way == "back")


# ---- interrupted, at every line ------------------------------------------------------------------

READING = {f.__code__ for f in (s3move._tables, s3move._report, s3move._open_elsewhere, s3move._compare)}


def killed_at(line, action, bucket):
    """Run `action` in a process that ends before the given executed line of s3move; False if it got through."""
    pid = os.fork()
    if pid == 0:
        count = 0

        def trace(frame, event, arg):
            nonlocal count
            if frame.f_code.co_filename != s3move.__file__ or frame.f_code in READING:
                return None
            if event == "line":
                count += 1
                if count == line:
                    os._exit(9)
            return trace
        s3move._sync = lambda path: None  # for a power cut; a killed process loses nothing that is written
        code = 1
        try:
            sys.settrace(trace)
            action()
            code = 0
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    code = os.waitstatus_to_exitcode(status)
    assert code in (0, 9), f"line {line}: {code}"
    bucket.load()
    return code == 9


def test_killed_at_any_line_on_the_way_in(tmp_path):
    seen, line = set(), 0
    template = tmp_path / "template.db"
    filled(template)
    before = picture(template)
    while True:
        line += 1
        path = tmp_path / str(line) / "locks.db"
        path.parent.mkdir()
        path.write_bytes(template.read_bytes())
        bucket = Bucket(path.with_name("bucket"))
        killed = killed_at(line, lambda: forward(path, bucket), bucket)
        sides = file_starts(path), bucket_starts(bucket)
        assert sides != (True, True), line
        assert path.exists(), line  # a missing file would let a ferry start with an empty state
        seen.add(sides)
        said = forward(path, bucket)
        assert (file_starts(path), bucket_starts(bucket)) == (False, True), (line, said)
        assert in_bucket(bucket) == before == picture(the(path, "before-s3")), line
        if not killed:
            break
    assert seen == {(True, False), (False, False), (False, True)} and line > 100


def test_killed_at_any_line_on_the_way_back(path, tmp_path):
    seen, line, full = set(), 0, Bucket()
    before = picture(path)
    forward(path, full)
    marker = path.read_bytes()
    while True:
        line += 1
        path = tmp_path / str(line) / "locks.db"
        path.parent.mkdir()
        if line % 2:  # onto the marker, and where there is nothing
            path.write_bytes(marker)
        bucket = Bucket(path.with_name("bucket"))
        bucket.objects, bucket.ids = dict(full.objects), dict(full.ids)
        killed = killed_at(line, lambda: back(path, bucket), bucket)
        sides = file_starts(path), bucket_starts(bucket)
        assert sides != (True, True), line
        seen.add(sides)
        said = back(path, bucket)
        assert (file_starts(path), bucket_starts(bucket)) == (True, False), (line, said)
        assert picture(path) == before, line
        assert not list(path.parent.glob("*.from-s3-*")), line
        if not killed:
            break
    assert seen == {(True, False), (False, False), (False, True)} and line > 100


# ---- answers that get lost -----------------------------------------------------------------------

@pytest.mark.parametrize("fault", ["before", "after", "late"])
@pytest.mark.parametrize("key", ["state", "lease"])
def test_an_unclear_answer_on_the_way_in(path, key, fault):
    before, bucket = picture(path), Bucket()
    write = bucket._send

    def send(save):
        if save.key == key:
            bucket._send, bucket.fault = write, fault
        return write(save)
    bucket._send = send
    with pytest.raises(MoveError) as error:
        forward(path, bucket)
    assert not file_starts(path)
    kept = the(path, "before-s3")
    if key == "state":  # nobody can start there, so the file may come back
        assert f"mv '{kept}' '{path}'" in str(error.value)
        assert not bucket_starts(bucket)
    else:
        assert "must not be used" in str(error.value) and "mv" not in str(error.value)
    bucket.land()
    forward(path, bucket)
    bucket.land()
    assert in_bucket(bucket) == before and bucket_starts(bucket)


def test_a_cut_off_move_never_takes_another_state_for_its_own(path, tmp_path):
    """Between the two runs somebody filled the bucket, even with the very same rows."""
    bucket, other = Bucket(), tmp_path / "copy.db"
    other.write_bytes(path.read_bytes())
    bucket.fault = "before"
    with pytest.raises(MoveError):
        forward(path, bucket)
    remote(bucket).initialize(other)
    with pytest.raises(MoveError, match="the state of another ferry.* mv '"):
        forward(path, bucket)
    with pytest.raises(MoveError, match="Use the same S3 settings"):
        import_state(path, remote(Bucket()), "https://s3.example.com/other")


def test_a_move_cut_off_at_its_very_end_leaves_the_working_ferry_alone(path):
    bucket = Bucket()
    write = bucket._send

    def send(save):
        if save.key == "lease":
            bucket._send, bucket.fault = write, "after"
        return write(save)
    bucket._send = send
    with pytest.raises(MoveError, match="may have reached S3"):
        forward(path, bucket)
    running = stores(remote(bucket))["state"]
    assert running.claim()
    running.saw_head(2, "b" * 40, NOW)
    writes = len(bucket.writes)
    assert "a ferry has worked with it since" in forward(path, bucket)
    assert len(bucket.writes) == writes and "already" in forward(path, bucket)
    running.saw_head(3, "c" * 40, NOW)
    running.release_claim()


def test_a_state_that_vanished_from_the_bucket_isnt_made_again_from_the_old_file(path):
    bucket = Bucket()
    write = bucket._send

    def send(save):
        if save.key == "lease":
            bucket._send, bucket.fault = write, "after"
        return write(save)
    bucket._send = send
    with pytest.raises(MoveError):
        forward(path, bucket)
    bucket.objects.clear()
    with pytest.raises(MoveError, match="isn't there any more"):
        forward(path, bucket)
    assert not bucket.objects


def test_the_way_out_that_is_printed_works(path):
    before, bucket = picture(path), Bucket()
    write = bucket._send

    def send(save):
        if save.key == "state":
            bucket._send, bucket.fault = write, "before"
        return write(save)
    bucket._send = send
    with pytest.raises(MoveError) as error:
        forward(path, bucket)
    subprocess.run(str(error.value).split("no lease was sent: ")[1], shell=True, check=True)
    assert picture(path) == before
    assert SQLiteState(path, deferred=True).claim()


@pytest.mark.parametrize("fault", ["before", "after", "late"])
def test_an_unclear_answer_on_the_way_back(path, fault):
    before, bucket = picture(path), Bucket()
    forward(path, bucket)
    write = bucket._send

    def send(save):
        if b'"moved"' in save.body:
            bucket._send, bucket.fault = write, fault
        return write(save)
    bucket._send = send
    with pytest.raises(MoveError, match="Run this again"):
        back(path, bucket)
    assert not file_starts(path)
    if fault == "late":  # it lands while the second run waits for the lease
        clock = Clock()

        def sleep(seconds):
            clock.now += seconds
            bucket.land()
        with pytest.raises(MoveError, match="renewed"):
            back(path, bucket, clock, sleep=sleep)
    back(path, bucket)
    bucket.land()
    assert picture(path) == before and not bucket_starts(bucket)


# ---- refusals on the way back --------------------------------------------------------------------

def test_a_running_ferry_keeps_its_bucket(path):
    bucket, clock = Bucket(), Clock()
    forward(path, bucket)
    running = remote(bucket, clock)
    assert running.acquire(lambda: sqlite3.connect(":memory:"))

    def sleep(seconds):
        clock.now += seconds
        if running.renew_due():
            running.renew()
    with pytest.raises(MoveError, match="renewed its lease"):
        back(path, bucket, clock, sleep=sleep)
    assert running.may_start() and not file_starts(path)
    assert not list(path.parent.glob("*.from-s3-*"))
    said = back(path, bucket, clock)  # killed meanwhile: a minute later it can go
    assert "waiting a minute" in said and file_starts(path)
    clock.now += 100
    with pytest.raises(RuntimeError):
        running.renew()


def test_a_ferry_that_takes_the_lease_at_the_last_moment_wins(path):
    bucket, clock = Bucket(), Clock()
    forward(path, bucket)
    write, other = bucket._send, remote(bucket, clock)

    def send(save):
        if b'"moved"' in save.body:
            bucket._send = write
            assert not other.acquire(lambda: sqlite3.connect(":memory:"))
            clock.now += 61  # this command was stopped for a minute
            assert other.acquire(lambda: sqlite3.connect(":memory:"))
        return write(save)
    bucket._send = send
    with pytest.raises(MoveError, match="another ferry took the lease"):
        back(path, bucket, clock)
    assert not file_starts(path) and other.may_start()


def test_a_waiting_ferry_on_s3_never_gets_a_moved_bucket(path):
    bucket, clock = Bucket(), Clock()
    forward(path, bucket)
    waiting = stores(remote(bucket, clock))["state"]
    first = remote(bucket, clock)
    assert first.acquire(lambda: sqlite3.connect(":memory:"))
    assert not waiting.claim()
    first.release()
    back(path, bucket, clock)
    clock.now += 100
    with pytest.raises(ValueError):
        waiting.claim()
    waiting.release_claim()


def test_never_over_an_existing_file(path, tmp_path):
    bucket = Bucket()
    forward(path, bucket)
    lease = bucket.objects["lease"]
    for name, content in (("other.db", b"something"), ("empty.db", b""), ("copy.db", the(path, "before-s3").read_bytes())):
        other = tmp_path / name
        other.write_bytes(content)
        with pytest.raises(MoveError, match="never writes over one"):
            back(other, bucket)
        assert other.read_bytes() == content and bucket.objects["lease"] is lease
    elsewhere = tmp_path / "another" / "locks.db"
    filled(elsewhere)
    forward(elsewhere, Bucket())
    marker = elsewhere.read_bytes()
    with pytest.raises(MoveError, match="isn't the marker of a move into this bucket"):
        back(elsewhere, bucket)
    assert elsewhere.read_bytes() == marker


def test_a_full_disk_on_the_way_back_gives_the_bucket_back_at_once(path, monkeypatch):
    bucket = Bucket()
    forward(path, bucket)

    def full(self, data):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as m:
        m.setattr(s3move.Path, "write_bytes", full)
        with pytest.raises(MoveError, match="No space left.*can still be used"):
            back(path, bucket)
    assert not list(path.parent.glob("*.from-s3-*")) and not file_starts(path)
    assert remote(bucket).acquire(lambda: sqlite3.connect(":memory:"))  # without waiting a minute


def test_a_file_that_appears_at_the_last_moment_stays(path, tmp_path):
    bucket, other = Bucket(), tmp_path / "new.db"
    forward(path, bucket)
    write = bucket._send

    def send(save):
        if b'"moved"' in save.body:
            other.write_bytes(b"somebody's")
        return write(save)
    bucket._send = send
    for match in ("exists by now", "isn't from this move"):
        with pytest.raises(MoveError, match=match):
            back(other, bucket)
        assert other.read_bytes() == b"somebody's"
    other.unlink()
    back(other, bucket)
    assert file_starts(other)


def test_a_cut_off_way_back_isnt_finished_on_another_volume(path, tmp_path):
    bucket = Bucket()
    forward(path, bucket)
    real = s3move._put_in_place
    try:
        s3move._put_in_place = lambda *a: (_ for _ in ()).throw(KeyboardInterrupt)
        with pytest.raises(KeyboardInterrupt):
            back(path, bucket)
    finally:
        s3move._put_in_place = real
    other = tmp_path / "other-volume" / "locks.db"
    other.parent.mkdir()
    with pytest.raises(MoveError, match="a second copy could be started"):
        back(other, bucket)
    back(path, bucket)
    assert file_starts(path) and not bucket_starts(bucket)


def test_a_bucket_without_or_with_half_a_state(path):
    with pytest.raises(MoveError, match="has no `lease`"):
        back(path, Bucket())
    bucket = Bucket()
    forward(path, bucket)
    del bucket.objects["lease"]
    with pytest.raises(MoveError, match="was cut off"):
        back(path, bucket)


def test_cut_off_work_comes_back_and_is_named(path):
    bucket, clock = Bucket(), Clock()
    forward(path, bucket)
    crashed = stores(remote(bucket, clock))["state"]
    assert crashed.claim()
    job = crashed.open_job(dict(action="apply", pr=1))
    crashed.update_job(job, {"result": "running"})
    crashed.persistence.stop.set()
    clock.now += 100
    said = back(path, bucket, clock)
    assert "1 job(s) were cut off" in said and "don't know blocks" in said
    assert [row["id"] for row in SQLiteState(path).unfinished_jobs()] == [job]


# ---- serve ---------------------------------------------------------------------------------------

def test_a_ferry_refuses_what_has_moved_and_names_the_way_out(path):
    bucket = Bucket()
    forward(path, bucket)
    for file, match in ((path, "s3-export"), (the(path, "before-s3"), "old copy")):
        state = SQLiteState(file, deferred=True)
        with pytest.raises(StateMoved, match=match):
            state.claim()
        with open(f"{file}.owner") as owner:  # and lets go of the lock
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
    s3move.refuse_moved_bucket(remote(bucket))
    back(path, bucket)
    with pytest.raises(StateMoved, match="moved back into the file"):
        s3move.refuse_moved_bucket(remote(bucket))
    bucket.away = True
    s3move.refuse_moved_bucket(remote(bucket))
    assert SQLiteState(path, deferred=True).claim()


def test_a_cut_off_move_and_a_broken_marker_are_refused(path):
    path.write_bytes(MOVED + _encode(dict(id="1", to=WHERE, kept="x", stage="moving")) + b"\n")
    with pytest.raises(StateMoved, match="was cut off"):
        SQLiteState(path, deferred=True).claim()
    path.write_bytes(MOVED + b"[]\n")
    with pytest.raises(StateMoved, match="can't be read"):
        SQLiteState(path, deferred=True).claim()


def test_a_ferry_that_waits_for_the_file_doesnt_get_a_moved_one(path):
    waiting = SQLiteState(path, deferred=True)
    first = SQLiteState(path, deferred=True)
    assert first.claim() and not waiting.claim()
    first.release_claim()
    bucket = Bucket()
    write, held = bucket._send, []

    def send(save):
        held.append(waiting.claim())
        return write(save)
    bucket._send = send
    forward(path, bucket)
    assert held == [False, False]
    with pytest.raises(StateMoved):
        waiting.claim()


@pytest.mark.parametrize("kind", ["github", "gitlab"])
def test_a_waiting_serve_ends_when_the_state_moves_away(kind, repo, tmp_path):
    side = Restartable(kind, repo, tmp_path)
    side.svc.state = SQLiteState(side.db, deferred=True)
    side.svc.locks = SQLiteLocks(side.db, owner=side.svc.state)
    first, ended = SQLiteState(side.db, deferred=True), []
    assert first.claim()

    def run():
        try:
            serve(side.svc, "127.0.0.1", 0)
        except RuntimeError as error:
            ended.append(error)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    while not side.svc.standby:
        time.sleep(.01)
    time.sleep(.2)  # it has asked once, and asks again every second
    side.db.rename(side.db.with_name("away"))
    side.db.write_bytes(MOVED + _encode(dict(id="1", to=WHERE, kept="x", stage="moved")) + b"\n")
    first.release_claim()
    thread.join(timeout=20)
    assert not thread.is_alive() and isinstance(ended[0].__cause__, StateMoved)


# ---- the commands --------------------------------------------------------------------------------

S3 = {"FERRY_S3_ENDPOINT": "https://s3.example.com", "FERRY_S3_STATE_BUCKET": "state", "FERRY_S3_PREFIX": "a/",
      "FERRY_S3_ACCESS_KEY": "k", "FERRY_S3_SECRET_KEY": "s", "FERRY_JOB_TIMEOUT_MINUTES": "60"}


def test_the_commands(path, monkeypatch, capsys):
    bucket = Bucket()
    monkeypatch.setattr("ferry.s3serve.S3Store", lambda *a, **kw: bucket)
    for name, value in {**S3, "FERRY_LOCK_DB": str(path), "FERRY_AUDIT_DB": str(path.with_name("audit.db"))}.items():
        monkeypatch.setenv(name, value)
    before = picture(path)
    assert cli.main(["s3-import"]) == 0
    assert "https://s3.example.com/state/a, read back" in capsys.readouterr().out
    assert set(bucket.objects) == {"a/state", "a/lease"}
    monkeypatch.setattr(cli, "build_service_with_retry", lambda vcs: SQLiteState(path, deferred=True).claim())
    with pytest.raises(SystemExit, match="ferry serve: the state of .* moved to https://s3.example.com/state/a"):
        cli.main(["serve"])
    assert cli.main(["s3-export", str(path)]) == 0
    assert picture(path) == before
    with pytest.raises(SystemExit, match="ferry s3-import: .*already"):
        cli.main(["s3-import"])
    monkeypatch.delenv("FERRY_LOCK_DB")
    monkeypatch.delenv("FERRY_AUDIT_DB")
    with pytest.raises(StateMoved, match="moved back into the file"):  # as serve builds its stores
        cli._service_stores(None)
    with pytest.raises(SystemExit, match="name the state file"):
        cli.main(["s3-export"])
    monkeypatch.setenv("FERRY_JOB_TIMEOUT_MINUTES", "0")
    with pytest.raises(SystemExit, match="ferry s3-export: .*FERRY_JOB_TIMEOUT_MINUTES"):
        cli.main(["s3-export", str(path)])
    monkeypatch.delenv("FERRY_S3_ENDPOINT")
    with pytest.raises(SystemExit, match="set FERRY_S3_ENDPOINT"):
        cli.main(["s3-import", str(path)])


# ---- a change that is open while its ferry moves, on both code hosts -----------------------------

class Moving(Restartable):
    """The same service and code host, on whatever store has the state now."""
    def on(self, state, locks):
        s = self.svc
        self.w.locks = locks
        self.svc = self.w.svc = type(s)(settings=s.settings, vcs=s.vcs, locks=locks, workspace=s.workspace,
                                        secret=s.secret, runner_factory=s.runner_factory, clock=s.clock, state=state)
        if state.claim():
            self.svc.open_stores()
            self.svc.inventory_blocks.recover()
            self.svc.recover_acks()
        self.svc.standby = False
        self.svc.settings.job_timeout_minutes = 60

    def on_file(self):
        state = SQLiteState(self.db, deferred=True)
        self.on(state, SQLiteLocks(self.db, owner=state))

    def on_s3(self, bucket):
        self.on(**stores(remote(bucket)))

    def ask(self, command):
        self.say(command)
        outcome = self.one()
        assert outcome["ok"], self.said[-1]["body"]


@pytest.mark.parametrize("kind", ["github", "gitlab"])
def test_an_open_plan_applies_after_each_move(kind, repo, tmp_path):
    side = Moving(kind, repo, tmp_path, runs=[plan_with_deferred(), applied("ntp-1"), plan_with_deferred(),
                                              applied("ntp-1")])
    side.on_file()
    side.ask("/ferry plan")
    side.approve()
    side.svc.state.release_claim()
    bucket = Bucket()
    forward(side.db, bucket)

    side.on_s3(bucket)
    assert side.svc.locks.get("homelab").holder == 1
    side.ask("/ferry apply")  # the plan that the file's ferry made
    [host] = side.svc.state.defer_rows()
    side.ask("/ferry plan")
    side.svc.state.release_claim()
    back(side.db, bucket)

    side.on_file()
    assert side.svc.state.defer_rows() == [host] and host["host"] == "printer-1"
    side.ask("/ferry apply")  # and the one that the ferry on S3 made
    assert sorted(row["id"] for row in side.svc.state.jobs()) == [1, 2, 3, 4]
    side.svc.state.release_claim()
