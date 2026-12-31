"""Audit records (#152): every plan and apply `ferry serve` runs gets a permanent, immutable page.

A record is one JSON document: the header (repo, change, commit, inventory, limit, who, when, result,
trace id, ferry version), the roll-up (the change-first full report), every task result of every
host with its full diff, and the raw output (the ferry_events JSON lines and ansible-playbook's
stdout). Everything in it is redacted the way comments are: credential values and patterns masked,
diffs of sensitive paths hidden, no_log results without details.

Integrity: the record's canonical bytes (sorted-key compact JSON, UTF-8) have a sha256. The store
keeps the hash and an HMAC of `id:sha256` under the service's marker key; the comment's signed
marker carries the id and hash too. The page recomputes the hash on every read, so a changed row
shows as such, and `/runs/<id>/record.json` serves the exact bytes the hash is of.

Immutability: the store only inserts. A second record with the same id is refused, and SQLite
triggers abort any UPDATE or DELETE on the table. There is no endpoint that changes a record.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import sqlite3
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from .results import asked_lines, bound_asked, diff_paths, render_diff
from .sanitize import MASK, Redactor

RECORD_VERSION = 1

# ---- run ids: ULIDs ----------------------------------------------------------------------------

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
RUN_ID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def new_run_id(now: float | None = None) -> str:
    """A ULID: 48 bits of milliseconds, 80 random bits; sorts by time, never reused in practice."""
    ms = int((time.time() if now is None else now) * 1000) & ((1 << 48) - 1)
    n = (ms << 80) | int.from_bytes(os.urandom(10), "big")
    return "".join(_CROCKFORD[(n >> (5 * i)) & 31] for i in reversed(range(26)))


# ---- building a record -------------------------------------------------------------------------

_SENSITIVE_HIDDEN = "(sensitive path, diff hidden)"


def _diff_parts(diffs, target: str | None, red: Redactor) -> list[str]:
    parts = []
    for d in diffs or []:
        if not isinstance(d, dict):
            continue
        paths = diff_paths(d) + ([target] if target else [])
        if any(red.sensitive_path(p) for p in paths):
            shown = ", ".join(dict.fromkeys(p for p in paths if "/.ansible/tmp/" not in p))
            parts.append(f"{red.text(shown)}: {MASK} {_SENSITIVE_HIDDEN}")
            continue
        text = render_diff(d, target)
        if text:
            parts.append(red.text(text))
    return parts


def _sanitized_event(ev: dict, red: Redactor) -> dict:
    """An event as stored: diffs of sensitive paths replaced, no_log results without msg/diff, then
    every string redacted (credential values, patterns)."""
    ev = dict(ev)
    bound_asked(ev)
    if ev.get("type") == "result":
        if ev.get("no_log"):
            ev.pop("diff", None)
            ev["msg"] = None
        elif isinstance(ev.get("diff"), list):
            target = ev.get("target") if isinstance(ev.get("target"), str) else None
            kept = []
            for d in ev["diff"]:
                paths = (diff_paths(d) if isinstance(d, dict) else []) + ([target] if target else [])
                if any(red.sensitive_path(p) for p in paths):
                    kept.append({"hidden": f"{', '.join(dict.fromkeys(paths))} {_SENSITIVE_HIDDEN}"})
                else:
                    kept.append(d)
            ev["diff"] = kept
    text = red.text(json.dumps(ev, sort_keys=True, ensure_ascii=False)) or "{}"
    try:
        return json.loads(text)
    except ValueError:  # a redaction pattern cut through the JSON: keep the masked text, not the event
        return {"type": ev.get("type"), "redacted": text}


_DIFF_START = re.compile(r"^--- before(?:: (.*))?$")
_DIFF_AFTER = re.compile(r"^\+\+\+ after(?:: (.*))?$")
_DIFF_BODY = re.compile(r"^[ +\-@\\]")


def sanitize_log(log: str, red: Redactor) -> str:
    """ansible-playbook's stdout with --diff, redacted: a diff block whose before/after header names
    a sensitive path is replaced by one line, as in comments; then credential values and patterns
    are masked."""
    out: list[str] = []
    lines = (log or "").splitlines(keepends=True)
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _DIFF_START.match(line.rstrip("\n"))
        if m:
            paths = [m.group(1) or ""]
            j = i + 1
            if j < len(lines):
                a = _DIFF_AFTER.match(lines[j].rstrip("\n"))
                if a:
                    paths.append(a.group(1) or "")
            if any(p and red.sensitive_path(p.strip()) for p in paths):
                shown = ", ".join(dict.fromkeys(p.strip() for p in paths if p and "/.ansible/tmp/" not in p))
                out.append(f"--- {shown}: {MASK} {_SENSITIVE_HIDDEN}\n")
                j = i + 1
                while (j < len(lines) and _DIFF_BODY.match(lines[j])
                       and not (j > i + 1 and _DIFF_START.match(lines[j].rstrip("\n")))):
                    j += 1
                i = j
                continue
        out.append(line)
        i += 1
    return red.text("".join(out)) or ""


def task_results(events: list[dict], red: Redactor) -> list[dict]:
    """Every result event of the run, in order: host, task, role, status, and the full diff text
    (changed) or message (others). Redacted like the report."""
    out = []
    for ev in events:
        if ev.get("type") != "result":
            continue
        status = str(ev.get("status") or "")
        row = {"host": red.text(str(ev.get("host") or "")), "task": red.text(str(ev.get("task") or "")),
               "role": red.text(ev["role"]) if isinstance(ev.get("role"), str) else None,
               "status": status, "diff": "", "msg": ""}
        if ev.get("no_log"):
            row["msg"] = "no_log task: details hidden"
        else:
            target = ev.get("target") if isinstance(ev.get("target"), str) else None
            if status == "changed":
                row["diff"] = "\n".join(_diff_parts(ev.get("diff"), target, red))
                if target:
                    row["target"] = red.text(target)
                asked = [red.text(a) for a in asked_lines(ev)]
                if asked:
                    row["asked"] = asked
            msg = ev.get("msg")
            if isinstance(msg, (dict, list)):
                msg = json.dumps(msg, indent=2, sort_keys=True)
            if msg not in (None, ""):
                row["msg"] = red.text(str(msg))
        out.append(row)
    return out


def build_record(*, run_id: str, action: str, repo: str, change: int | None, sha: str, inventory: str,
                 user: str, at: float, result: dict, rollup: str, run, red: Redactor,
                 limit: str | None = None, run_limit: str | None = None, tags: str | None = None,
                 skip_tags: str | None = None, playbook: str | None = None, trace_id: str | None = None, version: str = "",
                 job_url: str = "", change_url: str = "", catchup_of: str | None = None) -> dict:
    """The record for one plan or apply (or a catch-up's, #154: `catchup_of` names the run whose
    deferred hosts it catches up). `rollup`: the full report (report.full, plain text);
    `run`: the RunResult (its events and log are redacted here)."""
    events = [_sanitized_event(ev, red) for ev in (run.events or [])]
    hosts = {}
    for name, h in sorted(run.hosts.items()):
        hosts[red.text(name)] = {"state": h.state, "ok": h.ok, "changed": h.changed, "failed": h.failed,
                                 "skipped": h.skipped, "unreachable": bool(h.unreachable),
                                 "blocked": red.text(h.blocked) if h.blocked else None}
        if h.deferred:  # #154
            hosts[red.text(name)]["deferred"] = {"reasons": [red.text(r) for r in h.deferred.get("reasons") or []],
                                                 "until": h.deferred.get("until")}
    return {
        "v": RECORD_VERSION,
        "id": run_id,
        "action": action,
        "repo": repo,
        "change": change,
        "change_url": change_url,
        "sha": sha,
        "inventory": inventory,
        "limit": red.text(limit) if limit else None,
        "run_limit": red.text(run_limit) if run_limit else None,
        "tags": tags,
        "skip_tags": skip_tags,
        "user": user,
        "at": at,
        "result": result,
        "trace_id": trace_id,
        "ferry_version": version,
        "job_url": job_url,
        "rc": run.rc,
        "hosts": hosts,
        "rollup": rollup,
        "results": task_results(run.events or [], red),
        "events": "".join(json.dumps(ev, sort_keys=True, ensure_ascii=False) + "\n" for ev in events),
        "log": sanitize_log(run.log or "", red),
        **({"catchup_of": catchup_of} if catchup_of else {}),
        **({"playbook": playbook} if playbook else {}),
    }


def canonical(record: dict) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def seal(key: bytes, run_id: str, sha256: str) -> str:
    return hmac.new(key, f"ferry-audit:{run_id}:{sha256}".encode(), hashlib.sha256).hexdigest()


# ---- the store ---------------------------------------------------------------------------------

class AuditExists(Exception):
    """A record with this id is already stored; records are never replaced."""


@dataclass
class Stored:
    id: str
    data: bytes          # the canonical record bytes, as read back
    sha256: str          # the hash stored at write time
    mac: str
    hash_ok: bool        # sha256(data) == sha256
    mac_ok: bool | None  # seal matches under the service key (None: no key to check with)
    versions: int = 1
    delete_marker: bool = False
    storage_status: str = "stored"

    @property
    def intact(self) -> bool:
        return self.hash_ok and self.mac_ok is not False

    def record(self) -> dict:
        return json.loads(self.data)


class AuditStore:
    """Append-only SQLite store. Bodies are zlib-compressed canonical JSON."""

    def __init__(self, path: str | Path, key: bytes | None = None):
        self.path = str(path)
        self.key = key
        self._lock = threading.Lock()
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        try:
            self._initialize()
        except BaseException:
            self._db.close()
            raise

    def _initialize(self) -> None:
        self._db.execute("PRAGMA journal_mode=DELETE" if self.path != ":memory:" else "PRAGMA journal_mode=MEMORY")
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS audit_runs (id TEXT PRIMARY KEY, repo TEXT NOT NULL,"
                " change INTEGER, action TEXT NOT NULL, inventory TEXT NOT NULL, sha TEXT NOT NULL,"
                " user TEXT, at REAL NOT NULL, verdict TEXT, sha256 TEXT NOT NULL, mac TEXT NOT NULL,"
                " size INTEGER NOT NULL, body BLOB NOT NULL)")
            self._db.execute("CREATE INDEX IF NOT EXISTS audit_runs_change ON audit_runs (repo, change, at)")
            for op in ("UPDATE", "DELETE"):
                self._db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS audit_runs_no_{op.lower()} BEFORE {op} ON audit_runs "
                    f"BEGIN SELECT RAISE(ABORT, 'audit records are immutable'); END")
            # #154: what happened later to a run's deferred hosts (catch-up applied, superseded, ...),
            # appended to the run's page. Append-only like the records, each line sealed.
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS audit_followups (seq INTEGER PRIMARY KEY AUTOINCREMENT,"
                " run_id TEXT NOT NULL, at REAL NOT NULL, body TEXT NOT NULL, mac TEXT NOT NULL)")
            self._db.execute("CREATE INDEX IF NOT EXISTS audit_followups_run ON audit_followups (run_id, seq)")
            for op in ("UPDATE", "DELETE"):
                self._db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS audit_followups_no_{op.lower()} BEFORE {op} ON audit_followups "
                    f"BEGIN SELECT RAISE(ABORT, 'audit records are immutable'); END")

        # #156: live runs. `live_events` is a run's stream as the page saw it, append-only like the
        # records (one producer writes it; the SSE endpoint replays it for Last-Event-ID). `live_runs` is
        # bookkeeping, not part of any record or hash: when a run started and ended, its scope for the
        # ETA, and its host classes for the sealed page's board.
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS live_runs (id TEXT PRIMARY KEY, repo TEXT, change INTEGER,"
                " action TEXT NOT NULL, inventory TEXT NOT NULL, scope TEXT NOT NULL, started REAL NOT NULL,"
                " ended REAL, outcome TEXT, meta TEXT NOT NULL DEFAULT '{}')")
            self._db.execute("CREATE INDEX IF NOT EXISTS live_runs_eta ON live_runs (action, inventory, scope, ended)")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS live_events (run_id TEXT NOT NULL, seq INTEGER NOT NULL,"
                " body TEXT NOT NULL, PRIMARY KEY (run_id, seq))")
            for op in ("UPDATE", "DELETE"):
                self._db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS live_events_no_{op.lower()} BEFORE {op} ON live_events "
                    f"BEGIN SELECT RAISE(ABORT, 'live event logs are append-only'); END")
            # #198: a job's own page, one JSON document per job. Bookkeeping like live_runs. `job` is the
            # job's number in the state file, which starts again when that file is lost.
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS live_jobs (id TEXT PRIMARY KEY, job INTEGER, opened REAL NOT NULL,"
                " ended REAL, state TEXT NOT NULL)")
            self._db.execute("CREATE INDEX IF NOT EXISTS live_jobs_job ON live_jobs (job, opened)")
            self._db.execute("CREATE INDEX IF NOT EXISTS live_jobs_ended ON live_jobs (ended)")

    # ---- a job's own page (#198) ----

    def live_job_begin(self, pid: str, state: dict) -> None:
        if not RUN_ID_RE.match(pid or ""):
            raise ValueError(f"bad page id {pid!r}")
        with self._lock:
            self._db.execute("INSERT INTO live_jobs (id, job, opened, state) VALUES (?,?,?,?)",
                             (pid, state.get("job"), state["opened"], json.dumps(state, sort_keys=True)))

    def live_job_save(self, pid: str, state: dict) -> None:
        with self._lock:
            self._db.execute("UPDATE live_jobs SET job = ?, ended = ?, state = ? WHERE id = ?",
                             (state.get("job"), state.get("ended"), json.dumps(state, sort_keys=True), pid))

    def live_job_get(self, pid: str) -> dict | None:
        if not RUN_ID_RE.match(pid or ""):
            return None
        with self._lock:
            row = self._db.execute("SELECT state FROM live_jobs WHERE id = ?", (pid,)).fetchone()
        return json.loads(row[0]) if row else None

    def live_jobs_of(self, job: int) -> list[tuple[str, dict]]:
        """(id, state) of the pages of jobs with this number, newest first: more than one if the state file was
        lost, and the numbers started again."""
        with self._lock:
            rows = self._db.execute("SELECT id, state FROM live_jobs WHERE job = ? ORDER BY opened DESC, rowid DESC",
                                    (job,)).fetchall()
        return [(pid, json.loads(state)) for pid, state in rows]

    def live_jobs_unended(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT id, state FROM live_jobs WHERE ended IS NULL ORDER BY opened").fetchall()
        return [{"id": pid, "state": json.loads(state)} for pid, state in rows]

    def verdict(self, rid: str) -> str | None:
        """A stored record's verdict, or None without a record."""
        with self._lock:
            row = self._db.execute("SELECT verdict FROM audit_runs WHERE id = ?", (rid,)).fetchone()
        return None if row is None else row[0] or ""

    # ---- live runs (#156) ----

    def live_begin(self, rid: str, *, repo: str, change: int | None, action: str, inventory: str, scope: str,
                   started: float, meta: dict | None = None) -> None:
        if not RUN_ID_RE.match(rid or ""):
            raise ValueError(f"bad run id {rid!r}")
        with self._lock:
            self._db.execute("INSERT INTO live_runs (id, repo, change, action, inventory, scope, started, meta)"
                             " VALUES (?,?,?,?,?,?,?,?)", (rid, repo, change, action, inventory, scope, started,
                                                         json.dumps(meta or {}, sort_keys=True)))

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def live_append(self, rid: str, rows: list[tuple[int, str]]) -> None:
        """Append (seq, body) rows to a run's stream log."""
        if not rows:
            return
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._db.executemany("INSERT INTO live_events (run_id, seq, body) VALUES (?,?,?)",
                                     [(rid, seq, body) for seq, body in rows])
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def live_events(self, rid: str, after: int = 0, limit: int = 100000) -> list[tuple[int, str]]:
        with self._lock:
            return self._db.execute("SELECT seq, body FROM live_events WHERE run_id = ? AND seq > ? ORDER BY seq"
                                    " LIMIT ?", (rid, after, limit)).fetchall()

    def live_end(self, rid: str, ended: float, outcome: str, meta: dict | None = None) -> None:
        with self._lock:
            if meta is None:
                self._db.execute("UPDATE live_runs SET ended = ?, outcome = ? WHERE id = ? AND ended IS NULL",
                                 (ended, outcome, rid))
            else:
                self._db.execute("UPDATE live_runs SET ended = ?, outcome = ?, meta = ? WHERE id = ? AND ended IS NULL",
                                 (ended, outcome, json.dumps(meta, sort_keys=True), rid))

    def live_get(self, rid: str) -> dict | None:
        if not RUN_ID_RE.match(rid or ""):
            return None
        with self._lock:
            row = self._db.execute("SELECT id, repo, change, action, inventory, scope, started, ended, outcome, meta"
                                   " FROM live_runs WHERE id = ?", (rid,)).fetchone()
        return self._live_row(row) if row else None

    @staticmethod
    def _live_row(row) -> dict:
        keys = ("id", "repo", "change", "action", "inventory", "scope", "started", "ended", "outcome", "meta")
        d = dict(zip(keys, row))
        try:
            d["meta"] = json.loads(d["meta"] or "{}")
        except ValueError:
            d["meta"] = {}
        return d

    def live_unended(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT id, repo, change, action, inventory, scope, started, ended, outcome, meta"
                                    " FROM live_runs WHERE ended IS NULL ORDER BY started DESC LIMIT 200").fetchall()
        return [self._live_row(r) for r in rows]

    def live_history(self, action: str, inventory: str, scope: str, limit: int = 5) -> list[dict]:
        """The last `limit` sealed runs with this action, inventory and scope (for the ETA)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT id, repo, change, action, inventory, scope, started, ended, outcome, meta FROM live_runs"
                " WHERE action = ? AND inventory = ? AND scope = ? AND outcome = 'sealed' AND ended IS NOT NULL"
                " ORDER BY ended DESC LIMIT ?", (action, inventory, scope, limit)).fetchall()
        return [self._live_row(r) for r in rows]

    def add_followup(self, run_id: str, entry: dict) -> None:
        """Append a follow-up to a stored run (#154): {"at", "outcome", "hosts", "sha", "run"?, "note"?}."""
        if not RUN_ID_RE.match(run_id or ""):
            raise ValueError(f"bad audit run id {run_id!r}")
        body = json.dumps(entry, sort_keys=True, separators=(",", ":"))
        mac = seal(self.key, run_id, digest(body.encode())) if self.key else ""
        with self._lock:
            self._db.execute("INSERT INTO audit_followups (run_id, at, body, mac) VALUES (?,?,?,?)",
                             (run_id, float(entry.get("at") or time.time()), body, mac))

    def followups(self, run_id: str) -> list[dict]:
        """A run's follow-ups, oldest first; each with `intact` (its seal matches, or no key)."""
        with self._lock:
            rows = self._db.execute("SELECT body, mac FROM audit_followups WHERE run_id = ? ORDER BY seq",
                                    (run_id,)).fetchall()
        out = []
        for body, mac in rows:
            try:
                entry = json.loads(body)
            except ValueError:
                entry = {}
            ok = True if not self.key else hmac.compare_digest(mac or "", seal(self.key, run_id, digest(body.encode())))
            out.append({**(entry if isinstance(entry, dict) else {}), "intact": ok})
        return out

    def put(self, record: dict) -> tuple[str, str]:
        """Store a record; returns (id, sha256). Refuses an id that exists (AuditExists)."""
        rid = str(record.get("id") or "")
        if not RUN_ID_RE.match(rid):
            raise ValueError(f"bad audit run id {rid!r}")
        data = canonical(record)
        sha = digest(data)
        mac = seal(self.key, rid, sha) if self.key else ""
        verdict = (record.get("result") or {}).get("verdict", "")
        try:
            with self._lock:
                self._db.execute(
                    "INSERT INTO audit_runs (id, repo, change, action, inventory, sha, user, at, verdict,"
                    " sha256, mac, size, body) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, record.get("repo") or "", record.get("change"), record.get("action") or "",
                     record.get("inventory") or "", record.get("sha") or "", record.get("user"),
                     float(record.get("at") or time.time()), verdict, sha, mac, len(data),
                     zlib.compress(data, 6)))
        except sqlite3.IntegrityError as e:
            raise AuditExists(rid) from e
        return rid, sha

    def get(self, rid: str) -> Stored | None:
        if not RUN_ID_RE.match(rid or ""):
            return None
        with self._lock:
            row = self._db.execute("SELECT sha256, mac, body FROM audit_runs WHERE id = ?", (rid,)).fetchone()
        if row is None:
            return None
        sha, mac, body = row
        try:
            data = zlib.decompress(body)
        except zlib.error:
            data = b""
        hash_ok = digest(data) == sha
        mac_ok = None if not self.key else hmac.compare_digest(mac or "", seal(self.key, rid, sha))
        return Stored(rid, data, sha, mac, hash_ok, mac_ok)

    def list(self, repo: str | None = None, change: int | None = None, limit: int = 200) -> list[dict]:
        q = "SELECT id, repo, change, action, inventory, sha, user, at, verdict, sha256, size FROM audit_runs"
        where, args = [], []
        if repo:
            where.append("repo = ?")
            args.append(repo)
        if change is not None:
            where.append("change = ?")
            args.append(change)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY at DESC, rowid DESC LIMIT ?"  # same timestamp: insertion order
        args.append(max(1, min(int(limit), 1000)))
        with self._lock:
            rows = self._db.execute(q, args).fetchall()
        keys = ("id", "repo", "change", "action", "inventory", "sha", "user", "at", "verdict", "sha256", "size")
        return [dict(zip(keys, r)) for r in rows]


class AuditSink:
    """What the engine records to: the store, the public base URL pages are linked at, the repo."""

    def __init__(self, store: AuditStore, base_url: str, repo: str, *, allow_empty=False):
        base_url = (base_url or "").rstrip("/")
        if not (allow_empty and not base_url) and not re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:[0-9]+)?(/[A-Za-z0-9._~\-/]*)?", base_url):
            raise ValueError(f"FERRY_AUDIT_URL must be an http(s) base URL, not {base_url!r}")
        self.store = store
        self.base_url = base_url
        self.base_path = urlsplit(base_url).path.rstrip("/")
        self.repo = repo

    def put(self, record: dict) -> tuple[str, str]:
        return self.store.put(record)

    def url(self, run_id: str) -> str:
        return f"{self.base_url}/runs/{run_id}" if self.base_url else ""

    def job_url(self, page_id: str) -> str:
        return f"{self.base_url}/runs/job/{page_id}"


# ---- access -------------------------------------------------------------------------------------

@dataclass
class AuditAuth:
    """Who may read audit pages. `header`: a forward-auth proxy (authentik, oauth2-proxy with GitHub
    org/OIDC, ...) in front of ferry sets the user header; requests without it are refused, and with
    `groups` set, the groups header must name one of them. `off`: no check (local use only).

    The header is only trustworthy when the proxy is the only way to reach the audit listener:
    serve audit pages on their own port (FERRY_AUDIT_PORT) and let only the proxy reach it."""
    mode: str = "header"
    user_header: str = "x-authentik-username"
    groups_header: str = "x-authentik-groups"
    groups: tuple = ()

    def check(self, headers) -> tuple[bool, str]:
        """(allowed, who-or-reason)."""
        if self.mode == "off":
            return True, "anonymous (audit auth off)"
        user = (headers.get(self.user_header) or "").strip()
        if not user:
            return False, "sign-in required"
        if self.groups:
            have = {g.strip() for g in re.split(r"[|,]", headers.get(self.groups_header) or "") if g.strip()}
            if not have.intersection(self.groups):
                return False, "not in an allowed group"
        return True, user


def parse_auth(mode: str | None, user_header: str | None, groups_header: str | None,
               groups: str | None) -> AuditAuth:
    mode = (mode or "header").strip().lower()
    if mode not in ("header", "off"):
        raise ValueError(f"FERRY_AUDIT_AUTH must be header or off, not {mode!r}")
    return AuditAuth(mode=mode, user_header=(user_header or "x-authentik-username").strip().lower(),
                     groups_header=(groups_header or "x-authentik-groups").strip().lower(),
                     groups=tuple(g.strip() for g in (groups or "").split(",") if g.strip()))


# ---- rendering ----------------------------------------------------------------------------------

_CSS = """
body{font:14px/1.45 system-ui,sans-serif;margin:0 auto;max-width:1200px;padding:1rem 1.5rem;color:#1d1d1f}
h1{font-size:1.4rem}h2{font-size:1.2rem;border-bottom:1px solid #ddd;padding-bottom:.2rem;margin-top:2rem}
h3{font-size:1.05rem}h4{font-size:1rem}
pre{background:#f6f8fa;padding:.6rem;overflow:auto;font:12px/1.4 ui-monospace,monospace;white-space:pre}
code{font:12px ui-monospace,monospace;background:#f6f8fa;padding:0 .2rem}
table{border-collapse:collapse;margin:.5rem 0}td,th{border:1px solid #ddd;padding:.2rem .5rem;text-align:left;vertical-align:top}
details{margin:.3rem 0}summary{cursor:pointer}
.hdr td:first-child{font-weight:600;white-space:nowrap}.bad{color:#b00020;font-weight:600}.ok{color:#137333}
.s-changed{color:#b06000}.s-failed,.s-unreachable{color:#b00020}.s-ok{color:#137333}.s-skipped{color:#666}
.add{color:#137333}.del{color:#b00020}.hunk{color:#6f42c1}
"""


def _e(s) -> str:
    return html.escape("" if s is None else str(s), quote=True)


def _inline_md(text: str) -> str:
    out = _e(text)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"(?<![\w*])_(.+?)_(?![\w*])", r"<em>\1</em>", out)
    return out


def _diff_html(text: str) -> str:
    lines = []
    for line in text.splitlines():
        cls = ("hunk" if line.startswith("@@") else "add" if line.startswith("+") and not line.startswith("+++")
               else "del" if line.startswith("-") and not line.startswith("---") else "")
        lines.append(f'<span class="{cls}">{_e(line)}</span>' if cls else _e(line))
    return "<pre>" + "\n".join(lines) + "</pre>"


def markdown_html(md: str) -> str:
    """The small Markdown subset report.full(plain=True) writes: headings, ``` fences, pipe tables,
    bullet lists, paragraphs, **bold**, `code`, _em_. Everything is escaped first."""
    out: list[str] = []
    lines = md.splitlines()
    i = 0
    para: list[str] = []

    def flush():
        if para:
            out.append("<p>" + "<br>".join(_inline_md(p) for p in para) + "</p>")
            para.clear()

    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            flush()
            lang = line[3:].strip()
            j = i + 1
            body = []
            while j < len(lines) and not lines[j].startswith("```"):
                body.append(lines[j])
                j += 1
            out.append(_diff_html("\n".join(body)) if lang == "diff" else "<pre>" + _e("\n".join(body)) + "</pre>")
            i = j + 1
            continue
        m = re.match(r"^(#{1,4}) (.*)$", line)
        if m:
            flush()
            level = min(len(m.group(1)) + 1, 5)  # the page's own h1 is the header
            out.append(f"<h{level}>{_inline_md(m.group(2))}</h{level}>")
            i += 1
            continue
        if line.startswith("|"):
            flush()
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r"-+", c) for c in cells if c):
                    rows.append(cells)
                i += 1
            if rows:
                head, *rest = rows
                out.append("<table><tr>" + "".join(f"<th>{_inline_md(c)}</th>" for c in head) + "</tr>"
                           + "".join("<tr>" + "".join(f"<td>{_inline_md(c)}</td>" for c in r) + "</tr>" for r in rest)
                           + "</table>")
            continue
        if line.startswith("- "):
            flush()
            items = []
            while i < len(lines) and lines[i].startswith("- "):
                items.append(f"<li>{_inline_md(lines[i][2:])}</li>")
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue
        if not line.strip():
            flush()
        else:
            para.append(line)
        i += 1
    flush()
    return "\n".join(out)


def _when(at) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(at)))
    except (TypeError, ValueError):
        return ""


def _page(title: str, body: str) -> str:
    from .live import LIVE_CSS
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=robots content=noindex>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'><title>{_e(title)}</title>"
            f"<style>{_CSS}{LIVE_CSS}</style></head><body>{body}</body></html>")


def rollup_html(md: str) -> str:
    """The roll-up (report.full, plain) for the page (#156): Unexpected items open, Changes one
    collapsed row each (`ch-<id>`, the live page's rows), the rest as before."""
    sections: list[tuple[str, list[str]]] = [("", [])]
    for line in (md or "").splitlines():
        if line.startswith("## "):
            sections.append((line[3:].strip(), []))
        else:
            sections[-1][1].append(line)
    out = []
    for name, lines in sections:
        if name in ("Unexpected", "Changes"):
            out.append(f"<h3 id={'unexpected' if name == 'Unexpected' else 'changes-h'}>{_e(name)}</h3>")
            chunks: list[tuple[str, list[str]]] = [("", [])]
            for line in lines:
                if line.startswith("### "):
                    chunks.append((line[4:], []))
                else:
                    chunks[-1][1].append(line)
            head = "\n".join(chunks[0][1]).strip()
            if head:
                out.append(markdown_html(head))
            if name == "Changes" and len(chunks) > 1:
                out.append("<div class=tools><button type=button data-act=expand>Expand all</button></div>")
            rows = []
            for i, (title, body) in enumerate(chunks[1:]):
                if name == "Changes":
                    m = re.match(r"^(C\d+)\b", title)
                    rid = f' id="ch-{m.group(1)}"' if m else ""
                    rows.append(f"<details{rid} class=chg><summary>{_inline_md(title)}</summary>"
                                f"{markdown_html(chr(10).join(body))}</details>")
                else:
                    kind = "unexpected"
                    for k in ("failed", "unreachable", "blocked", "deferred"):
                        if title.lower().startswith(k):
                            kind = k
                    rows.append(f'<details id="ux-{i + 1}" class="ux k-{kind}" open><summary>{_inline_md(title)}</summary>'
                                f"{markdown_html(chr(10).join(body))}</details>")
            out.append(f"<div id={'changes' if name == 'Changes' else 'ux-all'}>" + "".join(rows) + "</div>")
        elif name:
            out.append(markdown_html(f"## {name}\n" + "\n".join(lines)))
        else:
            out.append(markdown_html("\n".join(l for l in lines if not l.startswith("# "))))
    return "\n".join(out)


FOLLOWUP_LABEL = {"applied": "✅ caught up", "superseded": "↪️ superseded", "deferred": "⏳ still deferred",
                  "not_clean": "❌ catch-up plan not clean", "apply_failed": "❌ catch-up apply had failures",
                  "covered": "✅ covered by a later apply", "not_merged": "✖️ change closed unmerged",
                  "overdue": "⚠️ overdue"}


def _followups_html(followups: list[dict], base: str) -> str:
    """#154: what happened to this run's deferred hosts afterwards, newest last."""
    items = []
    for f in followups:
        hosts = ", ".join(f"<code>{_e(h)}</code>" for h in (f.get("hosts") or [])[:50])
        link = ""
        if isinstance(f.get("run"), str) and RUN_ID_RE.match(f["run"]):
            link = f' · <a href="{base}/runs/{_e(f["run"])}">run</a>'
        sha = f' @ <code>{_e(str(f.get("sha") or "")[:12])}</code>' if f.get("sha") else ""
        note = f" · {_e(f['note'])}" if f.get("note") else ""
        bad = "" if f.get("intact", True) else ' <span class=bad>SEAL MISMATCH</span>'
        items.append(f"<li>{_e(_when(f.get('at')))}: {_e(FOLLOWUP_LABEL.get(f.get('outcome'), f.get('outcome')))}"
                     f" {hosts}{sha}{note}{link}{bad}</li>")
    return "<h2 id=catch-up>Catch-up of deferred hosts</h2><ul>" + "".join(items) + "</ul>"


def _sealed_bar(rec: dict, stored: Stored, live: dict | None) -> str:
    """The pinned bar of a sealed record (#156): verdict, what, how long, and the hash."""
    res = rec.get("result") or {}
    # The verdict's first words ("❌ plan is not clean"); the whole line stays in the roll-up.
    head = re.sub(r"\s*\(.*?\)", "", (res.get("verdict") or "").split(" · ")[0]).strip()
    verdict = _inline_md(head)
    took = ""
    if live and live.get("ended") and live.get("started"):
        from .live import duration
        took = f" · took {_e(duration(float(live['ended']) - float(live['started'])))}"
    title = f'ferry {rec.get("action", "")}: {rec.get("inventory", "")} @ {str(rec.get("sha", ""))[:8]}'
    ok = stored.intact
    seal = (f'🔒 sha256 <code>{_e(stored.sha256[:12])}…{_e(stored.sha256[-6:])}</code> '
            + ('<span class=ok>verified</span>' if ok else '<span class=bad>MISMATCH</span>'))
    bad = []
    for name, h in sorted((rec.get("hosts") or {}).items()):
        state = (h or {}).get("state")
        if state in ("failed", "unreachable", "blocked", "deferred"):
            from .live import slug
            cls = "bad" if state in ("failed", "unreachable") else "warn"
            glyph = {"failed": "✕", "unreachable": "⚠", "blocked": "⛔", "deferred": "⏳"}[state]
            bad.append(f'<a class={cls} href="#{slug("host", name)}">{glyph} {_e(name)} {_e(state)}</a>')
    wrong = " · ".join(bad[:6]) + (f" +{len(bad) - 6} more" if len(bad) > 6 else "") if bad else "Nothing needs attention."
    return (f'<div id=bar class=bar data-state=sealed><div class=l1><strong class=st>{verdict}</strong> · {_e(title)}{took}</div>'
            f'<div class=l2>{seal}</div><div class=wrong>{wrong}</div></div>')


def _sealed_board(rec: dict, live: dict | None) -> str:
    meta = (live or {}).get("meta") or {}
    classes = meta.get("classes")
    if not isinstance(classes, dict) or not classes:
        return ""
    from .live import board_html
    hosts = {name: {"status": (h or {}).get("state") or "ok", "changed": int((h or {}).get("changed") or 0)}
             for name, h in (rec.get("hosts") or {}).items()}
    members: dict[str, list[str]] = {}
    for name in sorted(hosts):
        members.setdefault(str(classes.get(name) or "unclassified"), []).append(name)
    order = [c for c in meta.get("class_order") or [] if c in members]
    order += sorted(c for c in members if c not in order)
    return board_html([(c, members[c]) for c in order], hosts)


def render_run(stored: Stored, base: str = "", followups: list[dict] | None = None,
               live: dict | None = None) -> str:
    """The audit page: header, roll-up, then Full output (every task result per host with its whole
    diff, then the raw events and stdout). Rendered from the stored bytes on every request."""
    try:
        rec = stored.record()
    except ValueError:
        rec = {}
    if not stored.hash_ok:
        integrity = ('<span class=bad>MISMATCH: the stored record does not hash to this value; '
                     'it was changed after ferry wrote it</span>')
    elif stored.mac_ok is False:
        integrity = ('<span class=bad>SEAL MISMATCH: the record matches its hash, but the hash is not sealed '
                     "by this ferry's key (the row was rewritten, or the webhook secret changed since)</span>")
    else:
        integrity = ('<span class=ok>verified</span>: the stored record hashes to this value'
                     + ("" if stored.mac_ok is None else " and its seal matches"))
    if stored.versions > 1 or stored.delete_marker:
        integrity += '<br><span class=bad>Oldest available version shown; additional versions or a delete marker exist.</span>'
    if stored.storage_status != "stored":
        integrity += '<br><span class=bad>Audit record is not stored yet.</span>' if stored.storage_status == "pending" else '<br><span class=bad>Pending audit record was dropped after the spool limit.</span>'
    if live and not rec.get("log") and (live.get("meta") or {}).get("output_notice"):
        integrity += '<br><span class=bad>' + _e(live["meta"]["output_notice"]) + '</span>'
    res = rec.get("result") or {}
    change = rec.get("change")
    change_cell = _e(f"#{change}" if change is not None else "")
    if rec.get("change_url") and re.match(r"^https?://", str(rec["change_url"])):
        change_cell = f'<a href="{_e(rec["change_url"])}">{change_cell}</a>'
    index = f'{base}/runs?{urlencode({"repo": rec.get("repo") or "", "change": change if change is not None else ""})}'
    rows = [
        ("Run", f'<code>{_e(stored.id)}</code> · <a href="{_e(index)}">all runs for this change</a>'),
        ("Action", _e(rec.get("action"))),
        ("Repository", _e(rec.get("repo"))),
        ("Change", change_cell),
        ("Commit", f'<code>{_e(rec.get("sha"))}</code>'),
        ("Inventory", _e(rec.get("inventory"))),
        *([("Catch-up of", f'<a href="{base}/runs/{_e(rec["catchup_of"])}"><code>{_e(rec["catchup_of"])}</code></a>')]
          if isinstance(rec.get("catchup_of"), str) and RUN_ID_RE.match(rec["catchup_of"]) else []),
        *([("Playbook", f'<code>{_e(rec["playbook"])}</code>')] if rec.get("playbook") else []),
        *([("Extra variables", f'<pre>{_e(rec["extra_vars"])}</pre>')] if rec.get("extra_vars") else []),
        ("Limit", _e(rec.get("limit") or "none") + (f' (ran with <code>{_e(rec.get("run_limit"))}</code>)'
                                                     if rec.get("run_limit") else "")),
        ("Tags", _e(", ".join(f"{k} {v}" for k, v in (("tags", rec.get("tags")), ("skip-tags", rec.get("skip_tags"))) if v)
                    or "all")),
        ("Triggered by", _e(rec.get("user"))),
        ("When", _e(_when(rec.get("at")))),
        ("Result", _inline_md(res.get("verdict") or "") + f' (ansible rc {_e(rec.get("rc"))})'),
        ("Trace", f'<code>{_e(rec.get("trace_id") or "none")}</code>'),
        ("ferry", _e(rec.get("ferry_version"))),
        ("sha256", f'<code>{_e(stored.sha256)}</code><br>{integrity}'),
    ]
    if rec.get("job_url") and re.match(r"^https?://", str(rec["job_url"])):
        rows.insert(-3, ("Job", f'<a href="{_e(rec["job_url"])}">{_e(rec["job_url"])}</a>'))
    title = f'ferry {rec.get("action", "")}: {rec.get("inventory", "")} @ {str(rec.get("sha", ""))[:8]}'
    if live and live.get("started"):
        rows.insert(-4, ("Started", _e(_when(live["started"]))))
    parts = [f'<main id=main data-run="{_e(stored.id)}" data-base="{_e(base)}" data-sealed=1>',
             _sealed_bar(rec, stored, live),
             '<details id=details><summary>Run details</summary>'
             '<table class=hdr>' + "".join(f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in rows) + "</table></details>",
             f'<p>Downloads: <a href="{base}/runs/{stored.id}/record.json">record.json</a> (the bytes the sha256 is of) · '
             f'<a href="{base}/runs/{stored.id}/events.jsonl">events.jsonl</a> · '
             f'<a href="{base}/runs/{stored.id}/output.txt">output.txt</a></p>',
             '<h2 id=rollup>Roll-up</h2>', _sealed_board(rec, live), rollup_html(rec.get("rollup") or "")]
    if followups:
        parts.append(_followups_html(followups, base))

    parts.append('<h2 id=full-output>Full output</h2>')
    hosts = rec.get("hosts") or {}
    by_host: dict[str, list[dict]] = {}
    for r in rec.get("results") or []:
        by_host.setdefault(r.get("host") or "", []).append(r)
    total = sum(len(v) for v in by_host.values())
    parts.append(f"<p>{total} task result(s) on {len(by_host)} host(s), in run order per host. Nothing is cut.</p>")
    for host in sorted(set(by_host) | set(hosts)):
        results = by_host.get(host, [])
        h = hosts.get(host) or {}
        counts = ", ".join(f"{k} {h[k]}" for k in ("ok", "changed", "failed", "skipped") if h.get(k))
        state = h.get("state") or ""
        open_ = " open" if state in ("failed", "unreachable", "blocked", "deferred") else ""
        from .live import slug
        parts.append(f'<details id="{slug("host", host)}"{open_}><summary><strong>{_e(host)}</strong> · <span class="s-{_e(state)}">{_e(state)}</span>'
                     f'{" · " + _e(counts) if counts else ""} · {len(results)} result(s)</summary>')
        if h.get("blocked"):
            parts.append(f"<p>Blocked: {_e(h['blocked'])}</p>")
        d = h.get("deferred")
        if isinstance(d, dict):
            reasons = "".join(f"<li>{_e(r)}</li>" for r in d.get("reasons") or [])
            parts.append(f"<p>Deferred{' until ' + _e(d['until']) if d.get('until') else ' (no ETA)'}:</p><ul>{reasons}</ul>")
        for r in results:
            name = (f"{r.get('role')}: " if r.get("role") else "") + str(r.get("task") or "")
            parts.append(f'<div><span class="s-{_e(r.get("status"))}">{_e(r.get("status"))}</span>: {_e(name)}'
                         + (f' → <code>{_e(r["target"])}</code>' if r.get("target") else "") + "</div>")
            if r.get("diff"):
                parts.append(_diff_html(r["diff"]))
            if r.get("asked") and not r.get("diff"):
                parts.append("<pre>" + _e("\n".join(r["asked"])) + "</pre>")
            if r.get("msg"):
                parts.append("<pre>" + _e(r["msg"]) + "</pre>")
        parts.append("</details>")
    events = rec.get("events") or ""
    log = rec.get("log") or ""
    parts.append(f'<h3 id=raw-events>Raw events (ferry_events JSON lines, {events.count(chr(10))} lines)</h3>'
                 f'<details><summary>show</summary><pre>{_e(events)}</pre></details>')
    parts.append(f'<h3 id=raw-output>Raw ansible-playbook output ({log.count(chr(10))} lines)</h3>'
                 f'<details><summary>show</summary><pre>{_e(log)}</pre></details>')
    verdict_word = (re.sub(r"[*_`]", "", res.get("verdict") or "").split() or [""])[0]
    verdict_word = verdict_word if verdict_word and not verdict_word[0].isalnum() else ""  # its glyph
    parts.append(f'<div id=sr class=sr aria-live=polite></div></main><script src="{_e(base)}/runs/live.js"></script>')
    return _page(f"{verdict_word} {title}".strip(), "\n".join(parts))


def render_index(rows: list[dict], repo: str | None, change: int | None, base: str = "",
                 running: list | None = None) -> str:
    what = " ".join(x for x in (repo or "", f"#{change}" if change is not None else "") if x) or "all"
    body = [f"<h1>ferry audit trail: {_e(what)}</h1>"]
    if running:  # #156: runs still going, first
        from .live import STATE_WORD
        body.append("<h2>Running now</h2><ul>")
        for r in running:
            m = r.meta
            body.append(f'<li>▶ {_e(STATE_WORD.get(r.state, r.state))} · ferry {_e(m.get("action"))}: '
                        f'{_e(m.get("inventory"))} @ <code>{_e(str(m.get("sha") or "")[:8])}</code>'
                        f'{" · #" + _e(m["change"]) if m.get("change") else ""} · '
                        f'<a href="{base}/runs/{quote(r.id)}">{_e(r.id)}</a></li>')
        body.append("</ul>")
    if not rows:
        body.append("<p>No runs recorded.</p>")
    else:
        body.append("<table><tr><th>when</th><th>action</th><th>inventory</th><th>change</th><th>commit</th>"
                    "<th>by</th><th>result</th><th>run</th></tr>")
        for r in rows:
            body.append(f"<tr><td>{_e(_when(r['at']))}</td><td>{_e(r['action'])}</td><td>{_e(r['inventory'])}</td>"
                        f"<td>{_e('' if r['change'] is None else '#' + str(r['change']))}</td><td><code>{_e(r['sha'][:8])}</code></td>"
                        f"<td>{_e(r['user'])}</td><td>{_inline_md(r['verdict'] or '')}</td>"
                        f'<td><a href="{base}/runs/{quote(r["id"])}">{_e(r["id"])}</a></td></tr>')
        body.append("</table>")
    return _page(f"ferry audit: {what}", "\n".join(body))
