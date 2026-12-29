"""Carry a ferry's state from its local file into S3 (`ferry s3-import`) and back (`ferry s3-export`).

One rule orders every step: first the side that is left can't be started any more, then the other side
can. A command that is killed in between leaves none startable, never two, and a second run goes on from
there. What makes a side startable is one thing each: the SQLite file under its name, and the object
`lease` in the bucket (without it no ferry works on a `state`).

The other processes are kept out by three things, none of them a timestamp:
- `<file>.owner`, the kernel lock every `ferry serve` since 0.18.0 holds until it ends;
- an exclusive SQLite transaction from the check to the swap, so not even a program that ignores the
  owner lock changes a row that isn't in the copy;
- the swap itself: the name then holds a text, not a database. An older or forgotten ferry can't open it,
  and SQLite refuses a write through a connection that was open before ("readonly database").

A move has an id. It travels in the copy (table `ferry_moves`), so the marker, the kept file and the bucket
can be told from those of another move. Everything else is copied as it is, whole file, not table by
table: a later version's tables come along too, and so does sqlite_sequence, which numbers the jobs.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import time
import uuid
import xml.etree.ElementTree as ET

from .s3state import Away, Fenced, InvalidState, S3State, _decode, _encode, _json
from .s3store import Lost, StoreError
from .state import MOVED, MOVED_ID, UNFINISHED, StateMoved, moved_note, owner_lock

MOVES = "ferry_moves"
TABLES = ("locks", "deliveries", "jobs", "heads", "pushers", "deferred", "applied")  # every state since 0.18
SWITCHES = ("disable-apply", "disable-autoplan")
BUSY_SECONDS = 5
IN_USE = "a program works on {}. Stop every ferry that uses it, then run this again"


class MoveError(RuntimeError):
    """The move can't go on; the text says why and what to do."""


# ---- a picture of a state ----------------------------------------------------------------------------

def _tables(db: sqlite3.Connection) -> dict[str, tuple[int, str]]:
    """Row count and digest per table, sqlite_sequence (the last job number) included."""
    names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    found = {}
    for name in sorted(names):
        if name == MOVES or (name.startswith("sqlite_") and name != "sqlite_sequence"):
            continue
        quoted = name.replace('"', '""')
        columns = [r[1] for r in db.execute(f'PRAGMA table_info("{quoted}")')]
        rows = sorted(map(repr, db.execute(f'SELECT * FROM "{quoted}"')))
        found[name] = len(rows), hashlib.sha256(repr((columns, rows)).encode()).hexdigest()
    return found


@contextmanager
def _open_picture(raw: bytes):
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        db.deserialize(raw)
        yield db


def _move_ids(raw: bytes) -> set[str]:
    with _open_picture(raw) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (MOVES,)).fetchone():
            return set()
        return {r[0] for r in db.execute(f"SELECT id FROM {MOVES}")}


def _note_move(db: sqlite3.Connection, move: str, way: str, at: float) -> None:
    db.execute(f"CREATE TABLE IF NOT EXISTS {MOVES} (id TEXT PRIMARY KEY, way TEXT NOT NULL, at REAL NOT NULL)")
    db.execute(f"INSERT INTO {MOVES} VALUES (?, ?, ?)", (move, way, at))


def _compare(before: dict, after: dict, what: str) -> None:
    wrong = sorted(n for n in before.keys() | after.keys() if before.get(n) != after.get(n))
    if wrong:
        raise MoveError(f"{what} differs from the original in: {', '.join(wrong)}. Nothing was started; "
                        "keep both and look at them before anything else")


def _report(tables: dict, db: sqlite3.Connection, out) -> None:
    last = db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'jobs'").fetchone()
    for name, (count, _) in tables.items():
        if name != "sqlite_sequence":
            out(f"  {name:<18}{count:>8}" + (f"   last number {last[0] if last else 0}" if name == "jobs" else ""))


def _check_whole(db: sqlite3.Connection, where: str) -> None:
    try:
        found = db.execute("PRAGMA integrity_check(1)").fetchone()
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.OperationalError:
        raise  # busy or unreadable, not damaged
    except sqlite3.DatabaseError as error:
        raise MoveError(f"{where} is damaged or no ferry state ({error})") from None
    if found != ("ok",):
        raise MoveError(f"{where} is damaged ({found[0] if found else 'no answer'}). Restore a backup first")
    missing = [name for name in TABLES if name not in names]
    if missing:
        raise MoveError(f"{where} is no state of ferry 0.18 or later: it has no table {', '.join(missing)}")


def _unfinished(db: sqlite3.Connection) -> list[str]:
    found = [f"{action} job {number} is {result}" for number, action, result in db.execute(
        "SELECT id, action, result FROM jobs WHERE result IN (?, ?) ORDER BY id", UNFINISHED)]
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "runs" in names:
        found += [f"operator run {run} isn't finished" for (run,) in db.execute("SELECT id FROM runs ORDER BY id")]
    if "inventory_safety" in names:
        found += [f"apply {run} isn't finished" for (run,) in db.execute(
            "SELECT key FROM inventory_safety WHERE kind = 'running' ORDER BY key")]
    return found


# ---- the local side ----------------------------------------------------------------------------------

def _connect(path: Path) -> sqlite3.Connection:
    # mode=rw: a file that is gone must not come back empty.
    return sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=BUSY_SECONDS, isolation_level=None)


@contextmanager
def _exclusive(path: Path):
    """The only connection that can read or write the file, in one transaction. Nothing in this block may
    open the file another way: closing any handle of it would drop the process's locks."""
    try:
        with closing(_connect(path)) as db:
            # ferry never sets WAL, an operator's tool may have. Its changes lie in a second file, which the
            # swap would leave behind. Leaving WAL works only with no other connection open.
            db.execute("PRAGMA journal_mode = DELETE").fetchall()
            db.execute("BEGIN EXCLUSIVE")
            try:
                yield db
            finally:
                if db.in_transaction:
                    db.execute("ROLLBACK")
    except sqlite3.OperationalError as error:
        if "locked" in str(error) or "busy" in str(error):
            raise MoveError(IN_USE.format(path)) from None
        raise MoveError(f"{path}: {error}") from None
    except sqlite3.DatabaseError as error:
        raise MoveError(f"{path} is damaged or no ferry state ({error})") from None


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_marker(path: Path, note: dict) -> None:
    """Put the marker in the place of `path` in one rename. A crash leaves the old content or the new one."""
    text = MOVED + _encode(note) + (
        b"\nThis is not a database and must stay here: it keeps a ferry from starting with an empty state.\n"
        b"`ferry s3-export` with this file's name brings the state back.\n")
    new = path.with_name(path.name + ".marker")
    with open(new, "wb") as fh:
        fh.write(text)
        os.fchmod(fh.fileno(), path.stat().st_mode & 0o777)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        os.replace(new, path)
    except OSError:
        new.unlink()
        raise
    _sync(path.parent)


def _open_elsewhere(paths) -> list[str]:
    """Processes that have one of the files open, as far as this process may see: same machine, same
    container, same user. Finding none proves nothing; ferry opens its state anew for each access. The
    audit file is another matter: a ferry that keeps audit pages has it open as long as it runs."""
    wanted = {}
    for path in paths:
        try:
            seen = os.stat(path)
        except (OSError, TypeError):
            continue
        wanted[seen.st_dev, seen.st_ino] = str(path)
    found = []
    try:
        pids = [entry for entry in os.listdir("/proc") if entry.isdigit() and int(entry) != os.getpid()]
    except OSError:
        return []
    for pid in pids:
        try:
            handles = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for handle in handles:
            try:
                seen = os.stat(f"/proc/{pid}/fd/{handle}")
            except OSError:
                continue
            if (seen.st_dev, seen.st_ino) in wanted:
                found.append(f"process {pid} has {wanted[seen.st_dev, seen.st_ino]} open")
                break
    return found


@contextmanager
def _owner(path: Path):
    try:
        lock = owner_lock(path)
    except OSError as error:
        raise MoveError(f"can't lock {path}.owner ({error.strerror}). Run this as the user ferry runs as") from None
    if lock is None:
        raise MoveError(f"a ferry works on {path} (it holds {path}.owner). Stop it, wait until it has ended, "
                        "then run this again")
    with lock:
        yield


def _same_user(path: Path) -> None:
    if path.stat().st_uid != os.geteuid():
        raise MoveError(f"{path} belongs to another user. Run this as the user ferry runs as, "
                        "or ferry can't write its files afterwards")


# ---- the bucket --------------------------------------------------------------------------------------

def _refuse_versions(store) -> None:
    """A bucket with versions lets several writers win at the same moment, although a probe, which asks one
    after the other, passes. So ask the bucket. Suspended is refused too, although a race there has one winner
    (measured on Ceph 20.2.6): it had versions, and the same switch brings them back under a running ferry."""
    transport = getattr(store, "store", store)  # without the prefix: this is a question about the bucket
    try:
        status, _, body = transport._read("", query={"versioning": ""})
        root = ET.fromstring(body) if status == 200 else None
    except (StoreError, ET.ParseError, LookupError, ValueError):
        status, root = None, None
    if root is None or root.tag.rsplit("}", 1)[-1] != "VersioningConfiguration":
        raise MoveError("can't read whether the state bucket keeps versions"
                        + (f" (HTTP {status})" if status else "") + ", and one that does is no place for a lease")
    state = next((e.text for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "Status"), None)
    if state:
        raise MoveError(f"the state bucket has versioning ({state.strip()}). With versions two ferries can own the "
                        "lease at the same time. Use a bucket that never had versions or object lock")


def _get(remote, key: str):
    try:
        return remote.store.get(key)
    except StoreError as error:
        raise MoveError(f"can't read `{key}` from S3: {error}. Run this again when it answers") from None


def _read_state(remote) -> tuple[dict, bytes]:
    found = _get(remote, "state")
    if found is None:
        raise MoveError("the bucket has no `state`")
    try:
        return _decode(found.body)
    except InvalidState:
        raise MoveError("the `state` in the bucket is damaged or of another format") from None


def _lease(remote) -> dict | None:
    found = _get(remote, "lease")
    if found is None:
        return None
    try:
        return _json(found.body)
    except InvalidState:
        raise MoveError("the `lease` in the bucket can't be read") from None


def refuse_moved_bucket(remote) -> None:
    """For serve: name the way out where S3State only finds a lease it can't accept. An unreachable store
    isn't an answer; ownership decides then."""
    try:
        found = remote.store.get("lease")
        note = _json(found.body).get("moved") if found else None
    except (StoreError, InvalidState):
        return
    if note is not None:
        raise StateMoved(f"the state of this bucket moved back into the file {note.get('file')} on "
                         f"{note.get('host')}. Set FERRY_LOCK_DB and unset FERRY_S3_ENDPOINT, or run "
                         "`ferry s3-import` into another prefix or bucket")


def _create(remote, key: str, body) -> bool:
    """Create one object; False if it exists by now. Each write has an S3State of its own, never one that
    owns the lease: these objects are made before anybody can."""
    writer = S3State(remote.store, remote.run_store, clock=remote.clock)
    result, _ = writer._write(key, body(writer))
    return not isinstance(result, Lost)


# ---- into S3 -----------------------------------------------------------------------------------------

def import_state(path, remote, where: str, *, audit_db=None, switch_dir=None, out=print, now=time.time) -> None:
    path = Path(path).resolve()
    if not path.exists():
        raise MoveError(f"{path} doesn't exist")
    _same_user(path)
    with _owner(path):
        note = moved_note(path)
        if note == {}:
            raise MoveError(f"{path} is the old copy of a state that has moved already")
        if note is None:
            note = _leave_file(path, remote, where, audit_db, switch_dir, out, now)
        elif note["to"] != where:
            raise MoveError(f"the state of {path} moved, or was moving, to {note['to']}, not to {where}. "
                            "Use the same S3 settings")
        elif note["stage"] == "moved":
            out(f"{path} has moved to {where} already, nothing to do")
            return
        else:
            out(f"going on with the move of {path} that was cut off")
        kept = path.with_name(note["kept"])
        try:
            _arrive(path, kept, note, remote, out)
        except (Away, StoreError) as error:
            raise MoveError(f"{error}. {_way_out(path, kept)}") from None
        except (Fenced, InvalidState):
            raise MoveError(f"another program wrote to the bucket at the same moment. {_way_out(path, kept)}") from None
        _write_marker(path, {**note, "stage": "moved"})
        out(f"done. Start ferry with the FERRY_S3_* settings and without FERRY_LOCK_DB. The old file is {kept}; "
            "this version doesn't start on it, older ones would, so never point one there. Audit records stay in their own file")


def _way_out(path: Path, kept: Path) -> str:
    again = f"Run `ferry s3-import {path}` again to go on"
    if moved_note(kept) is None:
        return (f"No ferry can start on the file or on the bucket now. {again}. Or go back, which is safe since no "
                f"lease was sent: mv '{kept}' '{path}'")
    return f"The lease may have reached S3, so the file must not be used any more. {again}"


def _leave_file(path: Path, remote, where, audit_db, switch_dir, out, now) -> dict:
    """Everything that can say no, then the swap. Until the swap nothing has changed."""
    if not switch_dir:
        frozen = [name for name in SWITCHES if (path.parent / name).exists()]
        if frozen:
            raise MoveError(f"{', '.join(frozen)} is set in {path.parent}, and ferry on S3 doesn't look there: the "
                            "freeze would end with the move. Set FERRY_SWITCH_DIR, here and for ferry, or switch it on")
    _refuse_versions(remote.store)
    if _get(remote, "lease") is not None or _get(remote, "state") is not None:
        raise MoveError(f"{where} has a `lease` or a `state` already. Use another FERRY_S3_PREFIX or bucket")
    try:
        remote.probe()
    except Away as error:
        raise MoveError(str(error)) from None
    busy = _open_elsewhere([path, audit_db])
    if busy:
        raise MoveError(IN_USE.format(path) + ": " + "; ".join(busy))
    # A second name of this very file, left by a run that was killed just before the swap.
    for name in path.parent.glob(path.name + ".before-s3-*"):
        if name.samefile(path):
            name.unlink()
    move = uuid.uuid4().hex
    kept = path.with_name(f"{path.name}.before-s3-{move[:12]}")
    note = {"id": move, "to": where, "kept": kept.name, "stage": "moving", "at": now()}
    with _exclusive(path) as db:
        _check_whole(db, str(path))
        open_work = _unfinished(db)
        if open_work:
            raise MoveError(f"work isn't finished: {'; '.join(open_work[:5])}. Start the same ferry on this file once "
                            "more, let it settle that, stop it and run this again")
        try:
            os.link(path, kept)
            try:
                _write_marker(path, note)
            except OSError as error:
                if not path.samefile(kept):  # the swap is done, only the disk didn't confirm it
                    raise MoveError(f"{path}: {error.strerror}. Run this again to go on") from None
                kept.unlink()
                raise
        except OSError as error:
            raise MoveError(f"can't put the marker in the place of {path} ({error.strerror}); it needs the directory, "
                            "not a single mounted file, and hard links. Nothing has changed") from None
    out(f"{path} is out of use, kept as {kept.name}")
    return note


def _arrive(path: Path, kept: Path, note: dict, remote, out) -> None:
    if not kept.exists():
        raise MoveError(f"{kept} is missing: it holds the state that was moving. Put it back, or restore a backup")
    _refuse_versions(remote.store)
    remote.probe()
    with closing(_connect(kept)) as db:
        _check_whole(db, str(kept))
        before, raw = _tables(db), db.serialize()
        with _open_picture(raw) as picture:
            _note_move(picture, note["id"], "into S3", note["at"])
            raw = picture.serialize()
    if _get(remote, "state") is None:
        if _get(remote, "lease") is not None:
            raise MoveError("the bucket has a `lease` without a `state`: not from this move. " + _way_out(path, kept))
        if moved_note(kept) is not None:
            raise MoveError(f"this move had put the state into {note['to']}, and it isn't there any more. A ferry may "
                            f"have worked with it, so {kept} may be out of date. Restore the bucket, or decide by hand")
        _create(remote, "state", lambda writer: writer._body(raw))
    # Whatever is there now, by this run or by the one before it: only what S3 gives back counts.
    _, there = _read_state(remote)
    if note["id"] not in _move_ids(there):
        raise MoveError("the bucket has the state of another ferry. " + _way_out(path, kept))
    lease = _lease(remote)
    if lease is not None and (lease.get("epoch") != 0 or "moved" in lease):
        out("the state had reached S3, and a ferry has worked with it since: nothing left to carry over")
        return
    with _open_picture(there) as db:
        after = _tables(db)
        _compare(before, after, "what S3 gives back")
        out(f"taken into {note['to']}, read back and compared, every table is the same:")
        _report(after, db, out)
    if lease is None:
        with _exclusive(kept) as db:
            _compare(_tables(db), after, "S3 (the old file has changed meanwhile, a program still writes to it)")
            db.execute(f"PRAGMA application_id = {MOVED_ID}")
            db.execute("COMMIT")
        # From here on the bucket can be started. If somebody else's lease is there first, it is of a run of
        # this same move: the state it belongs to is ours.
        _create(remote, "lease", lambda writer: writer._body(released=True))


# ---- back into a file --------------------------------------------------------------------------------

def export_state(path, remote, where: str, *, switch_dir=None, out=print, now=time.time, sleep=time.sleep) -> None:
    path = Path(path).resolve()
    if not path.parent.is_dir():
        raise MoveError(f"{path.parent} doesn't exist")
    frozen = [name for name in SWITCHES if switch_dir and (Path(switch_dir) / name).exists()]
    if frozen and Path(switch_dir).resolve() != path.parent:
        out(f"careful: {', '.join(frozen)} is set in {switch_dir}. Give ferry the same FERRY_SWITCH_DIR again, or the "
            "freeze ends with the move")
    with _owner(path):
        lease = _lease(remote)
        if lease is None:
            raise MoveError(f"{where} has no `lease`: no ferry has worked there, or a move into it was cut off")
        if "moved" in lease:
            _finish_export(path, lease["moved"], remote, where, out)
            return
        _, raw = _read_state(remote)
        note = moved_note(path) if path.exists() else None
        if path.exists() and (not note or note["id"] not in _move_ids(raw)):
            raise MoveError(f"{path} exists and isn't the marker of a move into this bucket. Name a file that "
                            "doesn't exist; this command never writes over one")
        if path.exists():
            _same_user(path)
        try:
            _refuse_versions(remote.store)
        except MoveError as error:
            out(f"careful: {error}. Make sure that no ferry runs on it, this command can't rule it out")
        move = uuid.uuid4().hex
        part = path.with_name(f"{path.name}.from-s3-{move[:12]}")
        try:
            _take_over(remote, out, sleep)
            # The lease has changed hands: no earlier run can still finish, its files are of no use.
            for old in path.parent.glob(path.name + ".from-s3-*"):
                if old != part:
                    old.unlink()
            _write_part(part, remote, move, now(), out)
        except BaseException as error:
            _let_go(remote, part)
            if isinstance(error, (Away, StoreError, Fenced, InvalidState)):
                raise MoveError(f"{error}. Nothing has changed, run this again") from None
            if isinstance(error, (OSError, sqlite3.Error)):
                raise MoveError(f"can't write {part}: {error}. Nothing has changed, the bucket can still be used") from None
            raise
        moved = {"id": move, "at": now(), "file": str(path), "part": part.name, "host": socket.gethostname()}
        body = _encode({**_json(remote._body(released=True)), "moved": moved})
        try:
            # S3State accepts a lease with exactly five fields. The sixth shuts out every ferry on S3,
            # also one that waits already, and only the owner of the lease can write it (If-Match).
            result, _ = remote._write("lease", body, remote._lease_etag)
        except (Away, StoreError) as error:
            raise MoveError(f"{error}. No answer whether the bucket is closed. Run this again") from None
        if isinstance(result, Lost):
            part.unlink()
            raise MoveError("another ferry took the lease meanwhile. Stop it, then run this again")
        _put_in_place(path, part, out)


def _take_over(remote, out, sleep) -> None:
    """Own the lease by ferry's own rule: released, or unchanged for a minute. A change is a renewal."""
    first = None
    try:
        while True:
            seen = _get(remote, "lease")
            if first is None:
                first = seen
            elif seen is None or seen.etag != first.etag:
                raise MoveError("a ferry works on this bucket: it renewed its lease just now. Stop it, then run "
                                "this again")
            if remote.acquire(lambda: sqlite3.connect(":memory:")):  # we only want the lease here
                return
            if remote._loaded:  # ours, but the answers took longer than the lease is good for
                remote.renew()
                return
            if seen is first:
                out("the lease wasn't released: waiting a minute whether a ferry still renews it")
            sleep(2)
    except Fenced:
        raise MoveError("a ferry took the lease just now. Stop it, then run this again") from None
    except InvalidState:
        raise MoveError("the bucket's lease or state is damaged or of another format") from None


def _let_go(remote, part: Path) -> None:
    """A clean failure before the bucket is closed: ferry on S3 may start again at once."""
    try:
        if remote._loaded:
            remote.release()
    except Exception:
        pass  # it runs out within a minute
    part.unlink(missing_ok=True)


def _write_part(part: Path, remote, move: str, at: float, out) -> None:
    part.write_bytes(_read_state(remote)[1])
    with closing(_connect(part)) as db:
        _note_move(db, move, "out of S3", at)
    _sync(part)
    _sync(part.parent)  # its name too, before the bucket is closed for it
    _check_part(part, remote, out)


def _check_part(part: Path, remote, out) -> None:
    """The file as the disk gives it back, against the state as S3 gives it back."""
    _, raw = _read_state(remote)
    with _open_picture(raw) as db:
        there = _tables(db)
    with closing(_connect(part)) as db:
        _check_whole(db, str(part))
        here = _tables(db)
        _compare(there, here, "the file")
        out("written to a file, read back and compared, every table is the same:")
        _report(here, db, out)
        open_work = _unfinished(db)
        if open_work:
            out(f"careful: {len(open_work)} job(s) were cut off ({'; '.join(open_work[:5])}). ferry reports them when "
                "it starts; look whether Ansible still runs on a host")
        if "inventory_safety" in here:
            blocks = db.execute("SELECT count(*) FROM inventory_safety WHERE kind = 'block'").fetchone()[0]
            if blocks or any("apply" in line for line in open_work):
                out(f"careful: {blocks} inventory block(s) and cut-off applies are in this state. ferry 0.19 and older "
                    "don't know blocks and would apply there again. Release them first, or start a version that has them")


def _put_in_place(path: Path, part: Path, out) -> None:
    # A marker may be replaced, a file never. No ferry can create one meanwhile: we hold its owner lock.
    if path.exists() and not moved_note(path):
        raise MoveError(f"{path} exists by now. Move it away, then run this again: the state is in {part}")
    os.replace(part, path)
    _sync(path.parent)
    out(f"done. Start ferry with FERRY_LOCK_DB={path} and without FERRY_S3_ENDPOINT. The bucket keeps its last state; "
        "no ferry starts on it. A next move into S3 needs another FERRY_S3_PREFIX or bucket")


def _finish_export(path: Path, moved: dict, remote, where: str, out) -> None:
    """The bucket is closed. The file with this move's id is the one that counts, wherever it is."""
    if path.exists() and not moved_note(path):
        try:
            with closing(_connect(path)) as db:
                done = db.execute(f"SELECT 1 FROM {MOVES} WHERE id = ?", (moved["id"],)).fetchone()
        except sqlite3.DatabaseError:
            done = None
        if done:
            out(f"{path} has the state of {where} already, nothing to do")
            return
        raise MoveError(f"{path} exists and isn't from this move. This command never writes over a file")
    part = path.with_name(moved["part"])
    if not part.exists():
        raise MoveError(f"the state of {where} went to {moved['file']} on {moved['host']}. There is neither that file nor "
                        f"{moved['part']} beside {path}: use the volume of that run, or a second copy could be started")
    out("going on with the move that was cut off")
    _check_part(part, remote, out)
    _put_in_place(path, part, out)
