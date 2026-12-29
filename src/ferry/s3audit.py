"""Audit records on S3, with an index and bounded pending spool in shared state.

Bind only after takeover restores SQLite. persist() must synchronously save that
same database. A pending result is explicit: callers must inspect result.stored
and say the audit record is not stored yet. Never edit that comment afterwards.
"""
from contextlib import closing
from collections import OrderedDict
from dataclasses import dataclass
import hmac
import json
import logging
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

    def __init__(self, state, persist, clock):
        self.state, self.persist, self.clock = state, persist, clock
        self._database = None
        self._lock = threading.RLock()
        self.key = None
        self._dirty = False
        self._followups = OrderedDict()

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
            """)
        return self

    def _connection(self):
        if self._database is None:
            raise RuntimeError("S3 audit bind required")
        connection = self._database() if callable(self._database) else sqlite3.connect(self._database)
        connection.row_factory = sqlite3.Row
        return closing(connection)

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
            return
        db.execute("INSERT OR IGNORE INTO s3_audit_pending VALUES (?,?,?,?,?)",
                   (identifier, kind, rid, body, self.clock()))
        while True:
            count, size = db.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(body)),0) FROM s3_audit_pending").fetchone()
            if count <= self.PENDING_LIMIT and size <= self.PENDING_BYTES:
                break
            row = db.execute("SELECT * FROM s3_audit_pending ORDER BY at,rowid LIMIT 1").fetchone()
            self._drop(db, row["id"], row["kind"], row["run_id"], row["body"])
            db.execute("DELETE FROM s3_audit_pending WHERE id=?", (row["id"],))
        db.commit()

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
                self._spool(db, rid, "run", rid, body)
            self._persist()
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
                self._spool(db, identifier, "followup", run_id, body)
            self._receipt(operation, result)
            self._persist()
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

    def close(self):
        if self._database is None:
            raise RuntimeError("S3 audit bind required")
