"""The service's own state, next to its locks: the webhook deliveries it has already seen, when
each PR head arrived (from the code host's signed pull_request events), and the last N jobs.

It lives in the SQLite file the service already owns (FERRY_LOCK_DB), so it survives a restart and
needs no extra volume. Every table is bounded: rows expire after a TTL and are capped in count.
Losing the file loses this history and frees every lock (see locks.SQLiteLocks), nothing else.

MemoryState is the same interface in memory, for tests and one-off runs.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import threading
from collections import OrderedDict
from contextlib import closing, contextmanager
from pathlib import Path

DELIVERY_TTL = 7 * 24 * 3600  # GitHub and GitLab let a person redeliver for days
DELIVERY_MAX_ROWS = 20_000
HEAD_TTL = 30 * 24 * 3600
HEAD_MAX_ROWS = 20_000
JOB_HISTORY = 200
# What the job history keeps: no error text or refusal reasons (they can name internal hosts and
# paths, and the history is served unauthenticated); those are on the PR and in the service log.
JOB_FIELDS = ("id", "action", "pr", "sha", "user", "inventory", "result", "started", "seconds", "trigger", "run_id", "subject", "limit", "mode", "certificate_serial", "counts", "display_name", "playbook", "reason", "tags", "skip_tags", "limit_host_count", "trace_id", "apply_tracked")
# A job opened when it was queued (#89) carries one of these results until it finishes. The jobs array lists
# finished jobs only; the ack comment's id is stored with the row and never served.
UNFINISHED = ("queued", "running")
UNFINISHED_FIELDS = ("id", "action", "pr", "sha", "user", "inventory", "limit", "tags", "skip_tags", "started",
                     "reason", "result", "ack", "apply_tracked")


class MemoryState:
    def __init__(self, job_history: int = JOB_HISTORY):
        self.job_history = max(1, job_history)
        self._jobs: list[dict] = []
        self._next_job = 1
        self._lock = threading.Lock()
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._heads: dict[int, tuple[str, float]] = {}  # pr -> (head, when it became the head)
        self._pushers: dict[int, set[str]] = {}  # pr -> users ferry saw push to it (#25)
        self._deferred: dict[tuple[str, str], dict] = {}  # (inventory, host) -> pending catch-up (#154)
        self._applied: dict[str, dict] = {}  # inventory -> the last commit ferry applied cleanly (#154)
        self._safety: dict[tuple[str, str], dict] = {}
        self._intake: dict[int, dict] = {}  # webhooks that were answered but not handled yet (#93)
        self._next_intake = 1

    def safety_put(self, kind: str, key: str, row: dict) -> None:
        with self._lock:
            self._safety[(kind, key)] = json.loads(json.dumps(row))

    def safety_rows(self, kind: str) -> list[dict]:
        with self._lock:
            return [json.loads(json.dumps(v)) for (k, _), v in self._safety.items() if k == kind]

    def safety_drop(self, kind: str, key: str) -> None:
        with self._lock:
            self._safety.pop((kind, key), None)

    def safety_drop_change(self, kind: str, change: int) -> None:
        """Remove retired plan evidence only; never a block, running record, or release audit."""
        if kind not in ("plan_hosts", "invalidated"):
            raise ValueError("not change-scoped plan evidence")
        with self._lock:
            for key, row in list(self._safety.items()):
                if key[0] == kind and row.get("pr") == change:
                    del self._safety[key]

    def block_put(self, row: dict) -> None:
        self.safety_put("block", row["run_id"], row)

    def blocks(self) -> list[dict]:
        return self.safety_rows("block")

    def block_audit(self) -> list[dict]:
        return self.safety_rows("release")

    def block_release(self, row: dict, audit: dict) -> None:
        # Audit and release are one operation: no block disappears with its explanation missing.
        with self._lock:
            key = ("block", row["run_id"])
            if self._safety.get(key) != row:
                raise LookupError("block changed")
            self._safety[("release", audit.get("release_id", row["run_id"]))] = dict(audit)
            del self._safety[key]
            self._safety.pop(("running", row["run_id"]), None)

    def first_sight(self, keys: list[str], now: float) -> bool:
        """Record these delivery keys; False if any of them was seen before (a duplicate)."""
        keys = [k for k in keys if k]
        with self._lock:
            for k, at in list(self._seen.items()):
                if at >= now - DELIVERY_TTL:
                    break
                del self._seen[k]
            if any(k in self._seen for k in keys):
                return False
            for k in keys:
                self._seen[k] = now
            while len(self._seen) > DELIVERY_MAX_ROWS:
                self._seen.popitem(last=False)
            return True

    def forget(self, keys: list[str]) -> None:
        """Un-see keys whose delivery wasn't acted on (queue full), so the code host's retry counts."""
        with self._lock:
            for k in keys:
                self._seen.pop(k, None)

    # ---- webhooks answered, not handled yet (#93, #137) --------------------------------------------
    # A row is what ferry needs of one event (service._Todo), saved in one step with the delivery's keys before the
    # code host hears "received". It goes in one step with the job's first row, or when the event is dealt with.

    def intake_put(self, keys: list[str], comment: str, now: float, rows: list[dict]) -> list[int] | str:
        """Record the delivery and its rows: their ids. Or what was seen before, and nothing is added:
        "delivery", or "comment" (another delivery of the same comment; its keys are recorded too)."""
        if not self.first_sight(keys, now):
            return "delivery"
        if comment and not self.first_sight([comment], now):
            return "comment"
        ids = []
        with self._lock:
            for row in rows:
                ids.append(self._next_intake)
                self._intake[self._next_intake] = json.loads(json.dumps(row))
                self._next_intake += 1
        return ids

    def intake_rows(self) -> list[tuple[int, dict]]:
        """What was answered and never dealt with, oldest first."""
        with self._lock:
            return sorted((i, dict(row)) for i, row in self._intake.items())

    def intake_set(self, row_id: int, row: dict) -> None:
        with self._lock:
            if row_id in self._intake:
                self._intake[row_id] = json.loads(json.dumps(row))

    def intake_drop(self, row_id: int, forget: list[str] = ()) -> None:
        """Dealt with. `forget`: it failed, so these keys may come again."""
        with self._lock:
            self._intake.pop(row_id, None)
        self.forget(list(forget))

    def claim(self) -> bool:
        return True  # in memory: nobody else can use it

    def release_claim(self) -> None:
        pass

    def saw_head(self, pr: int, sha: str, at: float) -> None:
        """The code host said `sha` was PR `pr`'s head at `at`. Keeps when the current head *became*
        the head: an event for the same head doesn't move that time; a different head (a push, a
        force-push back to an older commit) restarts it. Older events than the record are ignored."""
        with self._lock:
            cur = self._heads.get(pr)
            if cur is None or (cur[0] != sha and at > cur[1]):
                self._heads[pr] = (sha, at)

    def head_since(self, pr: int, sha: str) -> float | None:
        """When `sha` became PR `pr`'s head, if it's the head ferry last heard of; else None."""
        with self._lock:
            cur = self._heads.get(pr)
            return cur[1] if cur and cur[0] == sha else None


    def saw_pusher(self, pr: int, user: str, at: float) -> None:
        """A webhook said `user` pushed to PR `pr`. Their approvals of it won't count."""
        if user:
            with self._lock:
                self._pushers.setdefault(pr, set()).add(user)

    def pushers(self, pr: int) -> set[str]:
        with self._lock:
            return set(self._pushers.get(pr, set()))

    def record_job(self, job: dict, intake: int = 0) -> int:
        """Append a job (JOB_FIELDS only), keeping the newest job_history finished ones. An unfinished one is
        never dropped: it says what runs, and a restart needs it (#194). `intake`: the row of the webhook that
        asked for it, dropped in the same step, so a kill leaves one of the two and never both (#93)."""
        with self._lock:
            self._intake.pop(intake, None)
            row = {f: job.get(f) for f in JOB_FIELDS}
            row["id"] = self._next_job
            self._next_job += 1
            self._jobs.append(row)
            old = [j["id"] for j in self._jobs if j.get("result") not in UNFINISHED][:-self.job_history]
            self._jobs = [j for j in self._jobs if j["id"] not in old]
            return row["id"]

    def open_job(self, job: dict, intake: int = 0) -> int:
        """A job that was just queued (#89): a row with result "queued", finished by update_job."""
        return self.record_job({**job, "result": "queued"}, intake)

    def update_job(self, job_id: int, fields: dict) -> None:
        """Set fields (JOB_FIELDS, and "ack": the ack comment's id) of an opened job. LookupError if there is
        no such row: then nothing was saved."""
        with self._lock:
            for row in self._jobs:
                if row["id"] == job_id:
                    row.update({k: v for k, v in fields.items() if k in JOB_FIELDS[1:] or k == "ack"})
                    return
        raise LookupError(f"no row for job {job_id}")

    def unfinished_jobs(self) -> list[dict]:
        """Opened jobs that never finished (the service stopped): UNFINISHED_FIELDS, oldest first."""
        with self._lock:
            return [{k: j.get(k) for k in UNFINISHED_FIELDS}
                    for j in self._jobs if j.get("result") in UNFINISHED]

    def jobs(self, limit: int = 50) -> list[dict]:
        """The newest finished jobs first."""
        with self._lock:
            done = [{f: j.get(f) for f in JOB_FIELDS if f != "apply_tracked"}
                    for j in self._jobs if j.get("result") not in UNFINISHED]
            return list(reversed(done[-max(0, limit):])) if limit > 0 else []

    # ---- deferred hosts waiting for catch-up (#154) ------------------------------------------------
    # A row per (inventory, host) that an apply skipped because a guard deferred it: which change and
    # run skipped it, its reasons and ETA, and where catch-up stands ("merge": waiting for the change
    # to merge; "pending": main has it, the host doesn't yet). Bounded by the inventories' hosts.

    def defer_put(self, row: dict) -> None:
        with self._lock:
            self._deferred[(row["inventory"], row["host"])] = dict(row)

    def defer_rows(self, inventory: str | None = None) -> list[dict]:
        with self._lock:
            rows = [dict(r) for r in self._deferred.values()]
        return sorted((r for r in rows if inventory is None or r["inventory"] == inventory),
                      key=lambda r: (r["inventory"], r["host"]))

    def defer_drop(self, inventory: str, host: str) -> None:
        with self._lock:
            self._deferred.pop((inventory, host), None)

    def applied_put(self, inventory: str, row: dict) -> None:
        with self._lock:
            self._applied[inventory] = dict(row)

    def applied_get(self, inventory: str) -> dict | None:
        with self._lock:
            row = self._applied.get(inventory)
            return dict(row) if row else None


def _warn_network_storage(path: Path) -> None:
    """Best effort on Linux. Match the device, not the spelling of a bind mount or symlink."""
    try:
        target = path.resolve()
        dev = (target if target.exists() else target.parent).stat().st_dev
        device = f"{os.major(dev)}:{os.minor(dev)}"
        mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace")
    except (OSError, RuntimeError):
        return
    for line in mounts.splitlines():
        left, _, right = line.partition(" - ")
        if left.split()[2:3] != [device]:
            continue
        fs = right.partition(" ")[0]
        if fs in {"nfs", "nfs4", "cifs", "smb3", "ceph", "fuse.sshfs"}:
            logging.getLogger(__name__).warning(
                "State file on %s. Network drives are unsupported even if locking seems to work: "
                "ferry can't tell if two machines got the same lock. "
                "Keep the state file on local storage used by only one machine.", fs)
            return


class SQLiteState(MemoryState):
    def __init__(self, path: str | Path, job_history: int = JOB_HISTORY, *, deferred: bool = False):
        self.deferred = deferred
        self.job_history = max(1, job_history)
        self._claim, self._claim_mutex = None, threading.Lock()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _warn_network_storage(self.path)
        if not deferred:
            self.initialize()

    def initialize(self) -> None:
        with closing(self._connect()) as db:
            db.execute("CREATE TABLE IF NOT EXISTS deliveries (key TEXT PRIMARY KEY, seen REAL NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS deliveries_seen ON deliveries (seen)")
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT,"
                       " pr INTEGER, sha TEXT, user TEXT, inventory TEXT, result TEXT, started REAL, seconds REAL)")
            db.execute("CREATE TABLE IF NOT EXISTS heads (pr INTEGER PRIMARY KEY, sha TEXT NOT NULL, at REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS pushers (pr INTEGER NOT NULL, user TEXT NOT NULL, at REAL NOT NULL,"
                       " PRIMARY KEY (pr, user))")
            db.execute("CREATE TABLE IF NOT EXISTS deferred (inventory TEXT NOT NULL, host TEXT NOT NULL,"
                       " row TEXT NOT NULL, PRIMARY KEY (inventory, host))")
            db.execute("CREATE TABLE IF NOT EXISTS applied (inventory TEXT PRIMARY KEY, row TEXT NOT NULL)")
            # Safety records are deliberately outside bounded job history and change locks.
            db.execute("CREATE TABLE IF NOT EXISTS inventory_safety (kind TEXT NOT NULL, key TEXT NOT NULL,"
                       " row TEXT NOT NULL, PRIMARY KEY (kind, key))")
            db.execute("CREATE TABLE IF NOT EXISTS intake (id INTEGER PRIMARY KEY AUTOINCREMENT, row TEXT NOT NULL)")

        with closing(self._connect()) as db:
            existing = {r[1] for r in db.execute("PRAGMA table_info(jobs)")}
            for col in JOB_FIELDS[9:]:
                if col not in existing:
                    kind = "INTEGER" if col == "limit_host_count" else "TEXT"
                    db.execute(f'ALTER TABLE jobs ADD COLUMN "{col}" {kind}')
            if "ack" not in existing:
                db.execute('ALTER TABLE jobs ADD COLUMN "ack" INTEGER')

    def claim(self) -> bool:
        """Whether this ferry is the one that runs jobs on this state file. The kernel drops the claim with
        the process, however it ends. Only contention is retryable; other lock failures are fatal."""
        with self._claim_mutex:
            if self._claim is not None:
                return True
            fh = open(f"{self.path.resolve()}.owner", "a")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                return False
            except OSError:
                fh.close()
                raise
            self._claim = fh
            return True

    def release_claim(self) -> None:
        with self._claim_mutex:
            if self._claim is not None:
                self._claim.close()
                self._claim = None

    def _connect(self) -> sqlite3.Connection:
        if self.deferred and self._claim is None:
            raise RuntimeError("state database requires ownership")
        # isolation_level=None: we issue BEGIN IMMEDIATE ourselves. timeout waits out another writer.
        return sqlite3.connect(self.path, timeout=30, isolation_level=None)

    def safety_put(self, kind, key, row):
        with closing(self._connect()) as db:
            db.execute("INSERT OR REPLACE INTO inventory_safety VALUES (?, ?, ?)",
                       (kind, key, json.dumps(row, sort_keys=True)))

    def safety_rows(self, kind):
        with closing(self._connect()) as db:
            return [json.loads(r[0]) for r in db.execute(
                "SELECT row FROM inventory_safety WHERE kind = ? ORDER BY key", (kind,))]

    def safety_drop(self, kind, key):
        with closing(self._connect()) as db:
            db.execute("DELETE FROM inventory_safety WHERE kind = ? AND key = ?", (kind, key))

    def safety_drop_change(self, kind, change):
        if kind not in ("plan_hosts", "invalidated"):
            raise ValueError("not change-scoped plan evidence")
        with closing(self._connect()) as db:
            rows = db.execute("SELECT key, row FROM inventory_safety WHERE kind = ?", (kind,)).fetchall()
            db.executemany("DELETE FROM inventory_safety WHERE kind = ? AND key = ?",
                           [(kind, key) for key, row in rows if json.loads(row).get("pr") == change])

    def block_release(self, row, audit):
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                old = db.execute("SELECT row FROM inventory_safety WHERE kind = 'block' AND key = ?",
                                 (row["run_id"],)).fetchone()
                if old is None or json.loads(old[0]) != row:
                    raise LookupError("block changed")
                db.execute("INSERT OR REPLACE INTO inventory_safety VALUES ('release', ?, ?)",
                           (audit.get("release_id", row["run_id"]), json.dumps(audit, sort_keys=True)))
                db.execute("DELETE FROM inventory_safety WHERE kind IN ('block', 'running') AND key = ?",
                           (row["run_id"],))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def first_sight(self, keys, now):
        keys = [k for k in keys if k]
        if not keys:
            return True
        with self._step() as db:
            return self._sight(db, keys, now)

    @staticmethod
    def _sight(db, keys, now):
        db.execute("DELETE FROM deliveries WHERE seen < ?", (now - DELIVERY_TTL,))
        marks = ",".join("?" * len(keys))
        if db.execute(f"SELECT 1 FROM deliveries WHERE key IN ({marks}) LIMIT 1", keys).fetchone():
            return False
        db.executemany("INSERT INTO deliveries (key, seen) VALUES (?, ?)", [(k, now) for k in keys])
        db.execute("DELETE FROM deliveries WHERE key IN (SELECT key FROM deliveries"
                   " ORDER BY seen DESC LIMIT -1 OFFSET ?)", (DELIVERY_MAX_ROWS,))
        return True

    @contextmanager
    def _step(self):
        """One transaction: all of it is saved, or nothing."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def forget(self, keys):
        with closing(self._connect()) as db:
            db.executemany("DELETE FROM deliveries WHERE key = ?", [(k,) for k in keys if k])

    def intake_put(self, keys, comment, now, rows):
        keys = [k for k in keys if k]
        with self._step() as db:
            if keys and not self._sight(db, keys, now):
                return "delivery"
            if comment and not self._sight(db, [comment], now):
                return "comment"
            return [db.execute("INSERT INTO intake (row) VALUES (?)", (json.dumps(row, sort_keys=True),)).lastrowid
                    for row in rows]

    def intake_rows(self):
        with closing(self._connect()) as db:
            return [(i, json.loads(row)) for i, row in db.execute("SELECT id, row FROM intake ORDER BY id")]

    def intake_set(self, row_id, row):
        with closing(self._connect()) as db:
            db.execute("UPDATE intake SET row = ? WHERE id = ?", (json.dumps(row, sort_keys=True), row_id))

    def intake_drop(self, row_id, forget=()):
        with self._step() as db:
            db.execute("DELETE FROM intake WHERE id = ?", (row_id,))
            db.executemany("DELETE FROM deliveries WHERE key = ?", [(k,) for k in forget if k])

    def saw_head(self, pr, sha, at):
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT sha, at FROM heads WHERE pr = ?", (pr,)).fetchone()
                if row is None or (row[0] != sha and at > row[1]):
                    db.execute("INSERT OR REPLACE INTO heads (pr, sha, at) VALUES (?, ?, ?)", (pr, sha, at))
                db.execute("DELETE FROM heads WHERE at < ?", (at - HEAD_TTL,))
                db.execute("DELETE FROM heads WHERE pr IN (SELECT pr FROM heads ORDER BY at DESC LIMIT -1 OFFSET ?)",
                           (HEAD_MAX_ROWS,))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def head_since(self, pr, sha):
        with closing(self._connect()) as db:
            row = db.execute("SELECT at FROM heads WHERE pr = ? AND sha = ?", (pr, sha)).fetchone()
        return row[0] if row else None

    def saw_pusher(self, pr, user, at):
        if not user:
            return
        with closing(self._connect()) as db:
            db.execute("INSERT OR REPLACE INTO pushers (pr, user, at) VALUES (?, ?, ?)", (pr, user, at))
            db.execute("DELETE FROM pushers WHERE at < ?", (at - HEAD_TTL,))

    def pushers(self, pr):
        with closing(self._connect()) as db:
            return {r[0] for r in db.execute("SELECT user FROM pushers WHERE pr = ?", (pr,))}

    def record_job(self, job, intake=0):
        cols = JOB_FIELDS[1:]
        with self._step() as db:
            db.execute("DELETE FROM intake WHERE id = ?", (intake,))
            cur = db.execute(f"INSERT INTO jobs ({', '.join(chr(34) + c + chr(34) for c in cols)}) VALUES ({', '.join('?' * len(cols))})",
                             [json.dumps(job.get(c)) if c == "counts" and job.get(c) is not None else job.get(c) for c in cols])
            db.execute("DELETE FROM jobs WHERE id IN (SELECT id FROM jobs WHERE result IS NULL OR result NOT IN (?, ?)"
                       " ORDER BY id DESC LIMIT -1 OFFSET ?)", (*UNFINISHED, self.job_history))
            return cur.lastrowid

    def update_job(self, job_id, fields):
        cols = [c for c in fields if c in JOB_FIELDS[1:] or c == "ack"]
        if not cols:
            return
        values = [json.dumps(fields[c]) if c == "counts" and fields[c] is not None else fields[c] for c in cols]
        with closing(self._connect()) as db:
            cur = db.execute(f"UPDATE jobs SET {', '.join(chr(34) + c + chr(34) + ' = ?' for c in cols)} WHERE id = ?",
                             [*values, job_id])
            if cur.rowcount != 1:
                raise LookupError(f"no row for job {job_id}")

    def unfinished_jobs(self):
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT {', '.join(chr(34) + c + chr(34) for c in UNFINISHED_FIELDS)} FROM jobs"
                              " WHERE result IN (?, ?) ORDER BY id", UNFINISHED).fetchall()
        return [dict(zip(UNFINISHED_FIELDS, r)) for r in rows]

    def jobs(self, limit=50):
        if limit <= 0:
            return []
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT {', '.join(chr(34) + c + chr(34) for c in JOB_FIELDS)} FROM jobs"
                              " WHERE result IS NULL OR result NOT IN (?, ?) ORDER BY id DESC LIMIT ?",
                              (*UNFINISHED, limit)).fetchall()
        jobs = [dict(zip(JOB_FIELDS, r)) for r in rows]
        for job in jobs:
            job.pop("apply_tracked", None)
            if job.get('counts') is not None:
                job['counts'] = json.loads(job['counts'])
        return jobs

    def defer_put(self, row):
        with closing(self._connect()) as db:
            db.execute("INSERT OR REPLACE INTO deferred (inventory, host, row) VALUES (?, ?, ?)",
                       (row["inventory"], row["host"], json.dumps(row, sort_keys=True)))

    def defer_rows(self, inventory=None):
        with closing(self._connect()) as db:
            if inventory is None:
                rows = db.execute("SELECT row FROM deferred ORDER BY inventory, host").fetchall()
            else:
                rows = db.execute("SELECT row FROM deferred WHERE inventory = ? ORDER BY host", (inventory,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def defer_drop(self, inventory, host):
        with closing(self._connect()) as db:
            db.execute("DELETE FROM deferred WHERE inventory = ? AND host = ?", (inventory, host))

    def applied_put(self, inventory, row):
        with closing(self._connect()) as db:
            db.execute("INSERT OR REPLACE INTO applied (inventory, row) VALUES (?, ?)",
                       (inventory, json.dumps(row, sort_keys=True)))

    def applied_get(self, inventory):
        with closing(self._connect()) as db:
            r = db.execute("SELECT row FROM applied WHERE inventory = ?", (inventory,)).fetchone()
        return json.loads(r[0]) if r else None
