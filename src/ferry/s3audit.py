"""Audit records on S3, with an index and bounded pending spool in shared state.

Bind only after takeover restores SQLite. persist() must synchronously save that
same database. persist_later() is a non-raising, immediate dirty notification
for page metadata; production wiring supplies it and saves within about a second.
A pending result is explicit: callers must inspect result.stored
and say the audit record is not stored yet. Never edit that comment afterwards.
"""
from contextlib import closing
from collections import OrderedDict
from dataclasses import dataclass
import hmac
import json
import logging
import os
from pathlib import Path
import stat
import sqlite3
import threading

from .audit import (AuditExists, RUN_ID_RE, Stored, canonical, digest, new_run_id, seal)
from .s3state import Away

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PutResult:
    id: str
    sha256: str
    stored: bool

    def __iter__(self):
        # Existing callers unpack the identity; S3 wiring must also check stored.
        return iter((self.id, self.sha256))


class S3Audit:
    INDEX_LIMIT = 2000
    PENDING_LIMIT = 50
    PENDING_BYTES = 5 * 1024 * 1024

    def __init__(self, state, persist, clock, persist_later=None):
        self.state, self.persist, self.clock = state, persist, clock
        self.persist_later = persist if persist_later is None else persist_later
        self._database = None
        # Lock order: audit write lock -> persistence/state; state and persistence must never call back into audit writers.
        self._lock = threading.RLock()
        self.key = None
        self._dirty = False
        self._followups = OrderedDict()
        self._local_database = None

    def bind(self, *, database, key):
        if self._database is not None:
            raise RuntimeError("S3 audit already bound")
        self._database, self.key = database, key
        with self._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS s3_audit_index (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
                    repo TEXT, change INTEGER, action TEXT, inventory TEXT, sha TEXT,
                    user TEXT, at REAL, verdict TEXT, sha256 TEXT, size INTEGER,
                    stored INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS s3_audit_pending (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, run_id TEXT NOT NULL,
                    body BLOB NOT NULL, at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS s3_audit_dropped (
                    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, kind TEXT NOT NULL, sha256 TEXT, at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS live_jobs (
                    id TEXT PRIMARY KEY, job INTEGER, opened REAL NOT NULL, ended REAL, state TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS live_jobs_job ON live_jobs (job, opened);
                CREATE INDEX IF NOT EXISTS live_jobs_ended ON live_jobs (ended);
                CREATE TABLE IF NOT EXISTS live_runs (
                    id TEXT PRIMARY KEY, repo TEXT, change INTEGER, action TEXT, inventory TEXT,
                    scope TEXT, started REAL NOT NULL, ended REAL, outcome TEXT, meta TEXT NOT NULL DEFAULT '{}');
            """)
            main_path = db.execute("PRAGMA database_list").fetchone()[2]
        if not main_path:
            raise ValueError("S3 audit requires a file-backed database")
        self._local_database = Path(main_path).with_name(Path(main_path).name + ".live.sqlite3")
        mode = stat.S_IMODE(os.stat(main_path).st_mode)
        descriptor = os.open(self._local_database, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, mode)
        try:
            os.fchmod(descriptor, mode)
        finally:
            os.close(descriptor)
        with self._local_connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS local_runs (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS live_events (
                    run_id TEXT NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY (run_id, seq));
                CREATE TRIGGER IF NOT EXISTS live_events_no_update BEFORE UPDATE ON live_events
                    BEGIN SELECT RAISE(ABORT, 'live event logs are append-only'); END;
            """)
            # No DELETE trigger: this node-local working copy is not an audit
            # record; its rows expire when the corresponding metadata expires.
        return self

    def _connection(self):
        if self._database is None:
            raise RuntimeError("S3 audit bind required")
        connection = self._database() if callable(self._database) else sqlite3.connect(self._database)
        connection.row_factory = sqlite3.Row
        return closing(connection)

    def _local_connection(self):
        self._bound()
        connection = sqlite3.connect(self._local_database)
        connection.row_factory = sqlite3.Row
        return closing(connection)

    def _defer(self):
        # This only marks a pending snapshot; a real save precedes publication.
        try:
            self.persist_later()
        except Exception:
            log.exception("audit page persistence notification failed")

    def _id(self, rid):
        if self._database is None:
            raise RuntimeError("S3 audit bind required")
        if not RUN_ID_RE.fullmatch(rid or ""):
            raise ValueError("invalid audit run id")
        return rid

    def _envelope(self, rid, record):
        data = canonical(record)
        sha = digest(data)
        return canonical(dict(id=rid, data=data.decode(), sha256=sha,
                              mac=seal(self.key, rid, sha) if self.key else ""))

    def _stored(self, rid, body, *, versions=1, delete_marker=False, status="stored"):
        try:
            value = json.loads(body)
            data = value["data"].encode()
            sha, mac = value["sha256"], value["mac"]
            if not isinstance(sha, str) or not isinstance(mac, str):
                raise ValueError
            valid = digest(data) == sha and value["id"] == rid
            mac_ok = None if not self.key else hmac.compare_digest(mac, seal(self.key, rid, sha))
        except (ValueError, KeyError, TypeError, AttributeError, UnicodeError):
            data, sha, mac, valid, mac_ok = b"{}", "", "", False, False
        return Stored(rid, data, sha, mac, valid, mac_ok,
                      versions=versions, delete_marker=delete_marker, storage_status=status)

    def _persist(self):
        self._dirty = True
        self.persist()
        self._dirty = False

    def _index(self, db, record, sha, size, stored):
        db.execute("INSERT INTO s3_audit_index (id,repo,change,action,inventory,sha,user,at,verdict,sha256,size,stored)"
                   " VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET stored=excluded.stored",
                   (record["id"], record.get("repo", ""), record.get("change"), record.get("action", ""),
                    record.get("inventory", ""), record.get("sha", ""), record.get("user"),
                    record.get("at", self.clock()), (record.get("result") or {}).get("verdict", ""), sha, size, stored))
        db.execute("DELETE FROM s3_audit_index WHERE seq NOT IN (SELECT seq FROM s3_audit_index"
                   " ORDER BY at DESC, seq DESC LIMIT ?)", (self.INDEX_LIMIT,))

    def _drop(self, db, identifier, kind, rid, body):
        key = f"runs/{rid}" if kind == "run" else f"followups/{rid}/{identifier}"
        self.state.forget_record(key)
        if kind == "followup":
            db.execute("INSERT OR REPLACE INTO s3_audit_dropped VALUES (?,?,?,?,?)",
                       (identifier, rid, kind, digest(body), self.clock()))
            db.execute("DELETE FROM s3_audit_dropped WHERE id NOT IN"
                       " (SELECT id FROM s3_audit_dropped ORDER BY at DESC,rowid DESC LIMIT 500)")
        log.warning("pending audit record dropped after spool limit: %s", rid)

    def _spool(self, db, identifier, kind, rid, body):
        # An oversized entry must not evict the useful waiting records.
        if len(body) > self.PENDING_BYTES:
            self._drop(db, identifier, kind, rid, body)
            db.commit()
            return False
        db.execute("INSERT OR IGNORE INTO s3_audit_pending VALUES (?,?,?,?,?)",
                   (identifier, kind, rid, body, self.clock()))
        while True:
            count, size = db.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(body)),0) FROM s3_audit_pending").fetchone()
            if count <= self.PENDING_LIMIT and size <= self.PENDING_BYTES:
                break
            row = db.execute("SELECT * FROM s3_audit_pending ORDER BY at,rowid LIMIT 1").fetchone()
            self._drop(db, row["id"], row["kind"], row["run_id"], row["body"])
            db.execute("DELETE FROM s3_audit_pending WHERE id=?", (row["id"],))
        retained = db.execute("SELECT 1 FROM s3_audit_pending WHERE id=?", (identifier,)).fetchone() is not None
        db.commit()
        return retained

    def put(self, record):
        rid = self._id(str(record.get("id") or ""))
        body = self._envelope(rid, record)
        sha = digest(canonical(record))
        with self._lock:
            with self._connection() as db:
                existing = db.execute("SELECT * FROM s3_audit_index WHERE id=?", (rid,)).fetchone()
                pending = db.execute("SELECT body FROM s3_audit_pending WHERE id=?", (rid,)).fetchone()
            if existing and existing["sha256"] != sha:
                raise AuditExists(rid)
            if pending and self._stored(rid, pending["body"]).sha256 != sha:
                raise AuditExists(rid)
            if existing and existing["stored"]:
                self._persist()
                return PutResult(rid, sha, True)
            if not existing and not pending:
                try:
                    remote = self.state.read_run(rid)
                except Away:
                    remote = None
                if remote:
                    stored = self._stored(rid, remote.body)
                    if not stored.intact or stored.sha256 != sha:
                        raise AuditExists(rid)
            with self._connection() as db:
                self._index(db, record, sha, len(canonical(record)), False)
                retained = self._spool(db, rid, "run", rid, body)
            self._persist()
            if not retained:
                return PutResult(rid, sha, False)
            stored = True
            try:
                self.state.write_run(rid, body)
            except Away:
                stored = False
            with self._connection() as db:
                self._index(db, record, sha, len(canonical(record)), stored)
                if stored:
                    db.execute("DELETE FROM s3_audit_pending WHERE id=?", (rid,))
                db.commit()
            self._persist()
            return PutResult(rid, sha, stored)

    def get(self, rid):
        self._id(rid)
        try:
            record = self.state.read_run(rid)
        except Away:
            record = None
            unavailable = True
        else:
            unavailable = False
        if record:
            return self._stored(rid, record.body, versions=record.versions, delete_marker=record.delete_marker)
        with self._connection() as db:
            pending = db.execute("SELECT body FROM s3_audit_pending WHERE id=? AND kind='run'", (rid,)).fetchone()
            dropped = db.execute("SELECT 1 FROM s3_audit_index WHERE id=? AND stored=0", (rid,)).fetchone()
        if pending:
            return self._stored(rid, pending["body"], status="pending")
        if dropped:
            data = canonical(dict(id=rid, result={}, rollup="Audit record dropped after pending spool limit."))
            return Stored(rid, data, digest(data), "", True, None, storage_status="dropped")
        if unavailable:
            raise Away()
        return None

    def list(self, repo=None, change=None, limit=200):
        query = "SELECT id,repo,change,action,inventory,sha,user,at,verdict,sha256,size,stored FROM s3_audit_index"
        terms, args = [], []
        if repo:
            terms.append("repo=?")
            args.append(repo)
        if change is not None:
            terms.append("change=?")
            args.append(change)
        if terms:
            query += " WHERE " + " AND ".join(terms)
        args.append(max(1, min(int(limit), 1000)))
        with self._connection() as db:
            return [dict(row) for row in db.execute(query + " ORDER BY at DESC,seq DESC LIMIT ?", args)]

    def _receipt(self, operation, result):
        self._followups[operation] = result
        self._followups.move_to_end(operation)
        # After 200 receipts a repeat can write the same harmless note twice.
        while len(self._followups) > 200:
            self._followups.popitem(last=False)

    def add_followup(self, run_id, entry):
        self._id(run_id)
        body = self._envelope(run_id, entry)
        operation = run_id, digest(body)
        with self._lock:
            if operation in self._followups:
                result = self._followups[operation]
                self._persist()
                self._followups.move_to_end(operation)
                return result
            identifier = new_run_id(self.clock())
            result = PutResult(identifier, digest(canonical(entry)), False)
            with self._connection() as db:
                retained = self._spool(db, identifier, "followup", run_id, body)
            self._receipt(operation, result)
            self._persist()
            if not retained:
                return result
            stored = True
            try:
                self.state.write_followup(run_id, identifier, body)
            except Away:
                stored = False
            with self._connection() as db:
                if stored:
                    db.execute("DELETE FROM s3_audit_pending WHERE id=?", (identifier,))
                    db.commit()
            result = PutResult(identifier, digest(canonical(entry)), stored)
            self._receipt(operation, result)
            self._persist()
            return result

    def followups(self, run_id):
        self._id(run_id)
        try:
            rows = self.state.read_followups(run_id)
        except Away:
            rows = []
            unavailable = True
        else:
            unavailable = False
        entries = {}
        for identifier, body, versions, deleted in rows:
            stored = self._stored(run_id, body, versions=versions, delete_marker=deleted)
            entries[identifier] = {**stored.record(), "intact": stored.intact, "versions": versions,
                                   "delete_marker": deleted}
        with self._connection() as db:
            pending = db.execute("SELECT * FROM s3_audit_pending WHERE run_id=? AND kind='followup'", (run_id,)).fetchall()
            dropped = db.execute("SELECT * FROM s3_audit_dropped WHERE run_id=? AND kind='followup'", (run_id,)).fetchall()
        for row in pending:
            if row["id"] not in entries:
                stored = self._stored(run_id, row["body"], status="pending")
                entries[row["id"]] = {**stored.record(), "intact": stored.intact,
                                      "storage_status": "pending", "note": "Audit follow-up is not stored yet."}
        for row in dropped:
            entries.setdefault(row["id"], dict(at=row["at"], intact=False, storage_status="dropped",
                                               note="Audit follow-up dropped after pending spool limit."))
        if unavailable and not entries:
            raise Away()
        if unavailable:
            for entry in entries.values():
                entry["incomplete"] = True
                entry["note"] = entry.get("note", "") + " Audit store unavailable; other follow-ups may be missing."
        return sorted(entries.values(), key=lambda entry: entry.get("at", 0))

    def permanence(self, metrics=None):
        """Startup advisory only: inaccessible lock settings must never stop serve."""
        if self._database is None:
            raise RuntimeError("S3 audit bind required")
        try:
            status = self.state.permanence()
        except Exception:
            status = "unknown"
        value = {"retained": 1, "none": 0, "unlocked-retention": 0}.get(status, -1)
        reasons = {"none": "has no object lock", "unlocked-retention": "has no default retention"}
        if value != 1:
            log.warning("audit bucket %s; enable object lock and default retention for records "
                        "that nobody can change or delete", reasons.get(status, "lock settings cannot be queried"))
        if metrics is not None:
            metrics.set("ferry_audit_object_lock", value)
        return value

    def late_result(self, run_id):
        """Return a remotely stored, MAC-verified record, never a pending copy.

        The block reconciler must still match run/job/inventory/commit, clean
        outcome and positive evidence that Ansible ended by itself.
        """
        self._id(run_id)
        if not self.key:
            return None
        try:
            remote = self.state.read_run(run_id)
        except Away:
            return None
        if remote is None:
            return None
        stored = self._stored(run_id, remote.body, versions=remote.versions,
                              delete_marker=remote.delete_marker)
        if not stored.intact or stored.mac_ok is not True:
            return None
        try:
            record = stored.record()
        except ValueError:
            return None
        return record if isinstance(record, dict) and record.get("id") == run_id else None

    def deliver(self, record):
        """Fenced-owner delivery: write the sealed object, never touch shared state."""
        rid = self._id(str(record.get("id") or ""))
        self.state.write_run(rid, self._envelope(rid, record))
        return PutResult(rid, digest(canonical(record)), True)

    def flush(self):
        with self._lock:
            if self._dirty:
                self._persist()
            with self._connection() as db:
                rows = db.execute("SELECT * FROM s3_audit_pending ORDER BY at,id").fetchall()
            for row in rows:
                if row["kind"] == "run":
                    self.state.write_run(row["run_id"], row["body"])
                else:
                    self.state.write_followup(row["run_id"], row["id"], row["body"])
                with self._connection() as db:
                    db.execute("DELETE FROM s3_audit_pending WHERE id=?", (row["id"],))
                    if row["kind"] == "run":
                        db.execute("UPDATE s3_audit_index SET stored=1 WHERE id=?", (row["run_id"],))
                    db.commit()
                self._persist()

    OUTPUT_NOTICE = ("The live output of this run isn't available: ferry was restarted "
                     "on another machine while it ran.")

    def _bound(self):
        if self._database is None:
            raise RuntimeError("S3 audit bind required")

    def live_job_begin(self, pid, state):
        self._id(pid)
        with self._connection() as db:
            db.execute("INSERT INTO live_jobs (id,job,opened,state) VALUES (?,?,?,?)",
                       (pid, state.get("job"), state["opened"], json.dumps(state, sort_keys=True)))
            db.commit()
        self._defer()

    def live_job_save(self, pid, state):
        self._id(pid)
        with self._connection() as db:
            db.execute("UPDATE live_jobs SET job=?,ended=?,state=? WHERE id=?",
                       (state.get("job"), state.get("ended"), json.dumps(state, sort_keys=True), pid))
            db.execute("DELETE FROM live_jobs WHERE ended IS NOT NULL AND id NOT IN"
                       " (SELECT id FROM live_jobs WHERE ended IS NOT NULL ORDER BY ended DESC,rowid DESC LIMIT 500)")
            db.commit()
        self._defer()

    def live_job_get(self, pid):
        self._bound()
        if not RUN_ID_RE.fullmatch(pid or ""):
            return None
        with self._connection() as db:
            row = db.execute("SELECT state FROM live_jobs WHERE id=?", (pid,)).fetchone()
        return json.loads(row[0]) if row else None

    def live_jobs_of(self, job):
        with self._connection() as db:
            rows = db.execute("SELECT id,state FROM live_jobs WHERE job=? ORDER BY opened DESC,rowid DESC", (job,)).fetchall()
        return [(pid, json.loads(state)) for pid, state in rows]

    def live_jobs_unended(self):
        with self._connection() as db:
            rows = db.execute("SELECT id,state FROM live_jobs WHERE ended IS NULL ORDER BY opened").fetchall()
        return [dict(id=pid, state=json.loads(state)) for pid, state in rows]

    def verdict(self, rid):
        stored = self.get(rid)
        return None if stored is None else (stored.record().get("result") or {}).get("verdict", "")

    def live_begin(self, rid, *, repo, change, action, inventory, scope, started, meta=None):
        self._id(rid)
        meta = dict(meta or {})
        meta.pop("output_notice", None)
        with self._connection() as db:
            db.execute("INSERT INTO live_runs (id,repo,change,action,inventory,scope,started,meta) VALUES (?,?,?,?,?,?,?,?)",
                       (rid, repo, change, action, inventory, scope, started, json.dumps(meta, sort_keys=True)))
            db.commit()
        with self._local_connection() as local:
            local.execute("INSERT OR IGNORE INTO local_runs VALUES (?)", (rid,))
            local.commit()
        self._defer()

    def live_end(self, rid, ended, outcome, meta=None):
        self._id(rid)
        with self._connection() as db:
            if meta is None:
                db.execute("UPDATE live_runs SET ended=?,outcome=? WHERE id=? AND ended IS NULL", (ended, outcome, rid))
            else:
                meta = dict(meta)
                meta.pop("output_notice", None)
                db.execute("UPDATE live_runs SET ended=?,outcome=?,meta=? WHERE id=? AND ended IS NULL",
                           (ended, outcome, json.dumps(meta, sort_keys=True), rid))
            # Capture exact expired IDs while the shared write transaction is
            # held: a later begin must never be removed by local cleanup.
            expired = [row[0] for row in db.execute(
                "SELECT id FROM live_runs WHERE ended IS NOT NULL ORDER BY ended DESC,rowid DESC LIMIT -1 OFFSET 500")]
            db.executemany("DELETE FROM live_runs WHERE id=?", [(identifier,) for identifier in expired])
            db.commit()
        with self._local_connection() as local:
            for expired_id in expired:
                # Events can exist even if local registration previously failed.
                local.execute("DELETE FROM live_events WHERE run_id=?", (expired_id,))
                local.execute("DELETE FROM local_runs WHERE id=?", (expired_id,))
            local.commit()
        self._defer()

    def _live_row(self, row):
        value = dict(row)
        try:
            value["meta"] = json.loads(value["meta"] or "{}")
        except ValueError:
            value["meta"] = {}
        value["meta"].pop("output_notice", None)
        with self._local_connection() as local:
            present = local.execute("SELECT 1 FROM local_runs WHERE id=?", (value["id"],)).fetchone()
        if not present:
            value["meta"]["output_notice"] = self.OUTPUT_NOTICE
        return value

    def live_get(self, rid):
        self._bound()
        if not RUN_ID_RE.fullmatch(rid or ""):
            return None
        with self._connection() as db:
            row = db.execute("SELECT * FROM live_runs WHERE id=?", (rid,)).fetchone()
        return self._live_row(row) if row else None

    def live_unended(self):
        with self._connection() as db:
            rows = db.execute("SELECT * FROM live_runs WHERE ended IS NULL ORDER BY started DESC").fetchall()
        return [self._live_row(row) for row in rows]

    def live_history(self, action, inventory, scope, limit=5):
        with self._connection() as db:
            rows = db.execute("SELECT * FROM live_runs WHERE action=? AND inventory=? AND scope=?"
                              " AND outcome='sealed' AND ended IS NOT NULL ORDER BY ended DESC LIMIT ?",
                              (action, inventory, scope, limit)).fetchall()
        return [self._live_row(row) for row in rows]

    def live_append(self, rid, rows):
        self._id(rid)
        if not rows:
            return
        with self._local_connection() as local:
            local.executemany("INSERT INTO live_events (run_id,seq,body) VALUES (?,?,?)",
                              [(rid, seq, body) for seq, body in rows])
            local.commit()

    def live_events(self, rid, after=0, limit=100000):
        self._id(rid)
        with self._local_connection() as local:
            return [tuple(row) for row in local.execute(
                "SELECT seq,body FROM live_events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
                (rid, after, limit))]

    def close(self):
        if self._database is None:
            raise RuntimeError("S3 audit bind required")
