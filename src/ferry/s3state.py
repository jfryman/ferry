"""S3 ownership and SQLite snapshots, independent of service schema and lifecycle.

Each process uses a new instance. acquire() never creates a missing state; only
initialize() does, for a first start or by hand. There is no local-file fallback.
Pass a database path or a function OPENING a fresh SQLite connection: commit
before queueing save(), never share connections among threads. All callers of an
instance save the same database. Probe precedes setup or takeover. Renew every
ten seconds, independently of state saves.

Supported clocks count suspend, with rates between .9 and 1.1 local seconds per
real second. Owner validity is 40 local seconds from the FIRST send of a confirmed
claim or renewal; takeover observes an unchanged lease for 60 local seconds
from the ANSWER first showing it, not the request. A final check permits at most
TEN real seconds before spawn: 40/.9 + 10 = 490/9 < 600/11 = 60/1.1
(the margin is 10/99 real seconds). The three-second receipt window adds no time:
the lease is checked at the same instant. The pause budget starts at that single
clock sample and INCLUDES remaining guard execution/preemption, not just the
time after the function returns. The caller must include time spent in the guard.
Longer pauses and already-running jobs require caller certificate validation,
job limits, recovery waits and inventory blocks; this module cancels no jobs.

A request under way takes no right away: a start rests on the last CONFIRMED
renewal, counted from its first send, and a takeover needs LENGTH of an unchanged
lease observed after that send landed. This holds whether the next renewal lands,
fails or never answers. A write that failed, was lost or got no answer closes the
start until the next confirmed one. What a start needs in the store (its lock, its
running row) is the caller's: each has to be confirmed before the check.

A receipt can guard an apply only if its snapshot includes the committed running
row, unique run id, job limit and certificate end covering that limit. Check
may_start_apply() just before spawn. Opaque run/follow-up bodies MUST include
their unique run id; content comparison then identifies the immutable record.
Permanence inspection is advisory: callers log/measure warnings, never gate.
"""
import base64
import ctypes
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import sqlite3
import sys
import threading
import time
import uuid
import zlib

from .s3store import AccessDenied, BucketMissing, Lost, StoreError, Undecided, Unreachable

LOG = logging.getLogger(__name__)


class UnsafeStateBucket(RuntimeError):
    """Permanent setup refusal, distinct from a temporarily unreachable store."""


class Away(RuntimeError):
    cause = "state_not_saved"

    def __init__(self, reason="unavailable"):
        self.reason = reason
        super().__init__({
            "unavailable": "S3 unavailable; save retained",
            "versioning": "S3 bucket seems to keep versions; save retained",
            "probe": "S3 state conditional-write probe failed",
            "refused": "S3 refused save; save retained",
            "denied": "S3 refused the key; save retained",
        }[reason])


class Fenced(RuntimeError):
    def __init__(self, reason="takeover"):
        self.reason = reason
        super().__init__({"takeover": "S3 ownership lost permanently",
                          "self-conflict": "S3 own-writer conflict; instance stopped",
                          "versioning": "State bucket not confirmed never-versioned (s3:GetBucketVersioning required); stop all copies and recover trusted state into a new never-versioned bucket.",
                          "setup": "S3 setup already has state; stop all copies. Reinitialize from the verified source database into a new never-versioned bucket only if this installation was provably never owned; otherwise follow trusted-state recovery, reconciling audit and hosts, not the original setup database. Never overwrite live state",
                          "restore": "S3 restore failed; instance stopped"}[reason])


class InvalidState(RuntimeError):
    def __init__(self):
        super().__init__("S3 state missing, incompatible or invalid")


def continuous_clock():
    """Monotonic seconds including suspend; fail closed on unsupported systems."""
    if hasattr(time, "CLOCK_BOOTTIME"):
        return lambda: time.clock_gettime(time.CLOCK_BOOTTIME)
    if sys.platform == "darwin":
        library = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        class Timebase(ctypes.Structure):
            _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]
        scale = Timebase()
        library.mach_timebase_info(ctypes.byref(scale))
        library.mach_continuous_time.restype = ctypes.c_uint64
        return lambda: library.mach_continuous_time() * scale.numer / scale.denom / 1e9
    raise InvalidState()


@dataclass(frozen=True, repr=False)
class Receipt:
    owner: object
    epoch: int
    started: float
    sequence: int


@dataclass(repr=False)
class _Operation:
    body: bytes
    etag: str | None
    pending: object = None
    started: float = 0


def _json(body):
    try:
        result = json.loads(body)
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (ValueError, TypeError, UnicodeError):
        raise InvalidState() from None


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _connection(database, create=False):
    if isinstance(database, sqlite3.Connection):
        raise InvalidState()
    if callable(database):
        return database()
    # Snapshot inputs must exist; only restoration may create a new file.
    return sqlite3.connect(database) if create else sqlite3.connect(
        Path(database).absolute().as_uri() + "?mode=rw", uri=True)


def _snapshot(database):
    try:
        with closing(_connection(database)) as source, closing(sqlite3.connect(":memory:")) as copy:
            source.backup(copy)
            raw = copy.serialize()
            if raw[18:20] == b"\x02\x02":
                # The copy is complete; only its header asks for sidecar files.
                raw = raw[:18] + b"\x01\x01" + raw[20:]
            return raw
    except Exception:
        raise InvalidState() from None


def _decode(body):
    try:
        value = _json(zlib.decompress(body))
        if (value["version"] != 1 or type(value["epoch"]) is not int
                or type(value["counter"]) is not int or value["epoch"] < 0
                or value["counter"] < 1 or not isinstance(value["writer"], str)):
            raise ValueError
        raw = base64.b64decode(value["database"], validate=True)
        with sqlite3.connect(":memory:") as copy:
            copy.deserialize(raw)
            if copy.execute("pragma quick_check").fetchone() != ("ok",):
                raise ValueError
        return value, raw
    except (KeyError, ValueError, TypeError, sqlite3.Error, zlib.error):
        raise InvalidState() from None


@dataclass(frozen=True)
class RunRecord:
    body: bytes = field(repr=False)
    versions: int
    delete_marker: bool


class S3State:
    LENGTH = 60
    VALID = 40
    RENEW = 10
    START_WINDOW = 3
    VERSIONING_MAX_AGE = 300

    def __init__(self, store, run_store=None, *, clock=None):
        self.store = store
        self.run_store = run_store if run_store is not None else store
        self.clock = clock or continuous_clock()
        self.owner = uuid.uuid4().hex  # Never recover a previous process identity.
        self.epoch = self.counter = 0
        self._lease_etag = self._state_etag = None
        self._deadline = self._renew_at = 0
        self._confirmed_at = None
        self._loaded = self._fenced = self._probed = False
        self._state_pending = self._lease_pending = False
        self._observed = None
        self._ops, self._records, self._locks, self._lost = {}, {}, {}, {}
        self._lock_users = {}
        self._fenced_reason = "takeover"
        self._condition = threading.Condition(threading.RLock())
        self._saving = False
        self._wanted = None
        self._sequence = self._confirmed = 0
        self._receipt = None
        self._failure = False
        self._releasing = False
        self.versioning_status = "unknown"
        self._versioning_at = 0
        self._versioning_thread = None
        self._versioning_failed = False
        self._versioning_blocked = False
        self._versioning_off_at = None
        self._versioning_stale = False
        self._unsafe_bucket = None

    def _check_state_bucket(self):
        if self._unsafe_bucket:
            raise UnsafeStateBucket(self._unsafe_bucket)
        now = self.clock()  # The answer is never older than its question.
        try:
            status = self.store.versioning()
        except BucketMissing:
            self._unsafe_bucket = "S3 state bucket missing (NoSuchBucket); create the configured bucket"
            raise UnsafeStateBucket(self._unsafe_bucket) from None
        except Unreachable:
            raise Away() from None
        except StoreError as error:
            if error.status is not None and error.status >= 500:
                raise Away() from None
            self._unsafe_bucket = (
                f"S3 refused the key ({error.code}); check the access key id and the secret key"
                if error.code in ("InvalidAccessKeyId", "SignatureDoesNotMatch", "ExpiredToken") else
                "Cannot read state bucket versioning; require s3:GetBucketVersioning "
                "and a valid GetBucketVersioning response")
            raise UnsafeStateBucket(self._unsafe_bucket) from None
        self.versioning_status = status
        if status not in ("off", "suspended", "enabled"):
            self._unsafe_bucket = "Cannot read state bucket versioning; require s3:GetBucketVersioning"
        elif status != "off":
            self._unsafe_bucket = (
                "State bucket has enabled or suspended versioning/object lock; stop all ferry copies, "
                "copy lease/state/switches to a new never-versioned bucket, reconfigure and restart.")
        if self._unsafe_bucket:
            raise UnsafeStateBucket(self._unsafe_bucket)
        self._versioning_off_at = now
        self._refresh_versioning_age(now)
        self._versioning_at = now + 60

    def _schedule_versioning_check(self, now=None):
        # Only the daemon waits for configuration IO, never the renewal caller.
        with self._condition:
            now = self.clock() if now is None else now
            if (not self._loaded or self._fenced or now < self._versioning_at
                    or (self._versioning_thread and self._versioning_thread.is_alive())):
                return
            self._versioning_at = now + 60
            self._versioning_thread = threading.Thread(target=self._look_versioning, daemon=True)
            try:
                self._versioning_thread.start()
            except RuntimeError:  # No thread now: the last answer ages, renewals go on.
                LOG.error("S3 state bucket versioning check could not start")

    def _confirm_state_bucket(self):
        # A pre-write answer alone cannot exclude a switch during acquisition.
        # Failure here is terminal, not a retryable ownership attempt.
        try:
            self._check_state_bucket()
        except (Away, UnsafeStateBucket):
            self._deadline = 0
            self._fence("versioning")

    def _look_versioning(self):
        asked = self.clock()
        try:
            status = self.store.versioning()
            if status not in ("off", "suspended", "enabled"):
                raise StoreError("S3 GetBucketVersioning response invalid")
        except StoreError:
            if not self._versioning_failed:
                LOG.error("S3 state bucket versioning check failed; last status retained")
            self._versioning_failed = True
            return
        previous = self.versioning_status
        self.versioning_status = status
        if status != "off":
            self._versioning_blocked = True
        else:
            self._versioning_off_at = asked
            self._refresh_versioning_age(self.clock())
        self._versioning_failed = False
        if previous != status:
            LOG.error("S3 state bucket versioning changed: %s", status)

    @contextmanager
    def _lock(self, key):
        with self._condition:
            lock = self._locks.setdefault(key, threading.RLock())
            self._lock_users[key] = self._lock_users.get(key, 0) + 1
        try:
            with lock:
                yield
        finally:
            with self._condition:
                users = self._lock_users[key] - 1
                if users:
                    self._lock_users[key] = users
                else:
                    del self._lock_users[key]
                    # Count waiters as users too: never replace a lock while
                    # another writer or forgetter can still be using it.
                    if key not in ("lease", "state"):
                        del self._locks[key]

    @property
    def versioning_blocked(self):
        """Whether a runtime non-off answer permanently closed this process."""
        return self._versioning_blocked

    @property
    def confirmed_at(self):
        """First-send clock of the last confirmed own claim/renewal, or None.

        Read-only and nonblocking; uncertainty, release and closed gates never
        erase this observation or advance it without a confirmed lease write.
        """
        return self._confirmed_at

    def lease_over(self):
        """Whether LENGTH has elapsed since our last confirmed claim/renewal."""
        confirmed = self._confirmed_at
        return confirmed is not None and self.clock() - confirmed >= self.LENGTH

    def _refresh_versioning_age(self, now):
        with self._condition:
            stale = (self._versioning_off_at is not None
                     and now - self._versioning_off_at >= self.VERSIONING_MAX_AGE)
            if stale != self._versioning_stale:
                self._versioning_stale = stale
                if stale:
                    LOG.error("S3 state bucket versioning freshness expired; new starts closed")
                else:
                    LOG.info("S3 state bucket versioning freshness restored")
            return stale

    @property
    def versioning_stale(self):
        """Temporary freshness gate; only a readable off answer clears it.

        Independent of versioning_blocked, which remains a permanent latch.
        Checking freshness never waits for configuration transport.
        """
        return self._refresh_versioning_age(self.clock())

    def _alive(self):
        if self._fenced:
            raise Fenced(self._fenced_reason)

    def _fence(self, reason="takeover"):
        self._fenced_reason = reason
        self._fenced = True
        raise Fenced(reason)

    def _classify_lost(self, key):
        # Lost can follow a successful, superseded write. Re-read; never infer
        # that its contents were absent. Keep this obligation across read errors.
        current = self._read(key)
        if key not in self._lost:
            return  # Another thread settled this lost write during the read.
        if current is None:
            self._fenced = True
            raise InvalidState()
        try:
            value = _json(current.body) if key == "lease" else _decode(current.body)[0]
        except InvalidState:
            self._fenced = True
            raise
        if key == "state" and not self._loaded and value["epoch"] < self.epoch:
            # Until our fence lands, preserve the old owner's confirmed results.
            self._lost.pop(key, None)
            return
        own = value.get("owner" if key == "lease" else "writer") == self.owner
        self._fence("self-conflict" if own and value.get("epoch") == self.epoch else "takeover")

    def probe(self):
        self._check_state_bucket()
        try:
            self.store.probe()
            self._probed = True
        except StoreError as error:
            self._deadline = 0
            # An outage ends by itself; a store that doesn't keep the conditions won't.
            outage = isinstance(error, (Unreachable, Undecided)) or (error.status or 0) >= 500
            raise Away("unavailable" if outage else "probe") from None

    def permanence(self):
        return self.run_store.object_lock()

    def _read(self, key):
        try:
            return self.store.get(key)
        except StoreError as error:
            self._deadline = 0
            raise Away("denied" if isinstance(error, AccessDenied) else "unavailable") from None

    def _write(self, key, body, etag=None):
        # Locks are per object: slow state/audit transport never blocks renewal.
        with self._lock(key):
            if key in ("state", "lease"):
                self._alive()
                # A Lost awaiting classification is terminal uncertainty, not
                # an ordinary slow state save: neither ownership object may PUT.
                for lost in tuple(self._lost):
                    self._classify_lost(lost)
            operation = self._ops.setdefault(key, _Operation(body, etag, started=self.clock()))
            ownership = key in ("state", "lease")
            store = self.store if ownership else self.run_store
            confirmed = False
            try:
                # operation.started is the first send, never reset by retry.
                if operation.pending is not None:
                    result = store.retry(operation.pending)
                elif operation.etag is None:
                    result = (store.create if ownership else store.add)(key, operation.body)
                else:
                    result = store.replace(key, operation.body, operation.etag)
                confirmed = not isinstance(result, Lost)
            except (Undecided, AccessDenied) as error:
                operation.pending = error.save
                if ownership:
                    self._deadline = 0
                reason = ("versioning" if getattr(error, "_rejected_match", False) else
                          "denied" if isinstance(error, AccessDenied) else "unavailable")
                raise Away(reason) from None
            except StoreError as error:
                # WriteRefused, like authentication/uncertainty, carries its save.
                # Read/setup failures have no save and cannot become missing state.
                if hasattr(error, "save"):
                    operation.pending = error.save
                if ownership:
                    self._deadline = 0
                raise Away("refused" if hasattr(error, "save") else "unavailable") from None
            finally:
                # Pending means in doubt, not merely sent: whatever the answer to a request under way will be,
                # the last confirmed renewal covers a start until its own end (module docstring). A write that
                # ended without a confirmation, or lost, closes the start before anyone can look, and only the
                # next confirmed one opens it again. A retry changes nothing until then.
                if not confirmed and key == "state":
                    self._state_pending = True
                elif not confirmed and key == "lease":
                    self._lease_pending = True
            del self._ops[key]
            if key == "lease" and not isinstance(result, Lost):
                self._lease_pending = False
            if isinstance(result, Lost) and key in ("state", "lease"):
                self._lost[key] = operation
            return result, operation

    def _body(self, raw=None, released=False):
        with self._condition:
            self.counter += 1
            value = dict(epoch=self.epoch, counter=self.counter)
        if raw is None:
            return _encode(dict(value, owner=self.owner, length=self.LENGTH, released=released))
        return zlib.compress(_encode(dict(value, version=1, writer=self.owner,
            database=base64.b64encode(raw).decode("ascii"))))

    def initialize(self, database, only_lease=False):
        """Create-only setup. only_lease: found_at_start() saw a state that no copy ever owned."""
        with self._lock("state"), self._lock("lease"):
            self._alive()
            self._check_state_bucket()
            if not self._probed:
                self.probe()
            for key, body in (("state", self._body(_snapshot(database))),
                              ("lease", self._body(released=True))):
                if only_lease and key == "state":
                    continue
                result, _ = self._write(key, body)
                if isinstance(result, Lost):
                    self._fence("setup")
            self._confirm_state_bucket()

    def found_at_start(self):
        """What a first start finds: "lease", "new", "unowned", or a list of what speaks against a new installation.

        "new": nothing that ferry writes is there. "unowned": a setup that ended between its two objects. Only an answer that something isn't there counts as empty: a refusal or an outage is Away.
        """
        if self._read("lease") is not None:
            return "lease"
        state = self._read("state")
        found = [] if state is None or _decode(state.body)[0]["epoch"] == 0 else ["state"]
        found += [key for key in ("owned", "switches") if self._read(key) is not None]
        try:
            found += [prefix for prefix in ("runs/", "followups/") if self.run_store.list(prefix)]
            found += self.store.other_leases()
        except StoreError as error:
            if error.code == "NoSuchBucket":
                raise ValueError("S3 audit bucket missing (NoSuchBucket); create the configured bucket") from None
            raise Away("denied" if error.status in (401, 403) else "unavailable") from None
        if found and self._read("lease") is not None:
            return "lease"  # Another copy set up and started while this one was looking.
        return found or ("new" if state is None else "unowned")

    def mark_owned(self):
        """Written before a copy's first work, never removed. From then on a state with epoch 0 is not this one's."""
        try:
            self.store.create("owned", _encode(dict(owner=self.owner, epoch=self.epoch)))  # Lost: it is there.
        except StoreError as error:
            raise Away("denied" if isinstance(error, AccessDenied) else "unavailable") from None

    def _not_a_late_setup(self, body):
        """The creates of a setup can land at any time later, also over a state that was lost meanwhile.

        A copy raises the state's epoch before it writes the mark. So once the mark is seen, a state that is read
        after it and still has epoch 0 (or is gone) isn't the one that the mark belongs to.
        """
        if _decode(body)[0]["epoch"] == 0 and self._read("owned") is not None:
            now = self._read("state")
            if now is None or _decode(now.body)[0]["epoch"] == 0:
                raise InvalidState()

    def acquire(self, database):
        """Claim, fence and restore; a restoration error terminates this instance."""
        with self._lock("state"):
            self._alive()
            for key in ("state", "lease"):
                if key in self._lost:
                    self._classify_lost(key)
            if not self._probed:
                self.probe()
            if self._loaded:
                return self.may_start()
            with self._lock("lease"):
                if self._lease_etag is None or "lease" in self._ops:
                    lease = self._read("lease")
                    if lease is None:
                        raise InvalidState()
                    value = _json(lease.body)
                    if (set(value) != {"owner", "epoch", "length", "counter", "released"}
                            or not isinstance(value["owner"], str)
                            or type(value["epoch"]) is not int or value["epoch"] < 0
                            or type(value["counter"]) is not int or value["counter"] < 1
                            or value["length"] != self.LENGTH or type(value["released"]) is not bool):
                        raise InvalidState()
                    now = self.clock()  # Read ANSWER time; network delay is not observation.
                    if "lease" not in self._ops:
                        if self._observed is None or self._observed[0] != lease.etag:
                            self._observed = (lease.etag, now)
                        if not value["released"] and now - self._observed[1] < self.LENGTH:
                            return False
                        state = self._read("state")
                        if state is None:
                            raise InvalidState()
                        self._not_a_late_setup(state.body)  # Nor claim unreadable state.
                        self.epoch = value["epoch"] + 1
                    if self._lease_etag is None:
                        self._check_state_bucket()
                    result, operation = self._write("lease", self._body(), lease.etag)
                    if isinstance(result, Lost):
                        self._classify_lost("lease")
                    self._lease_etag = result.etag
                    self._confirmed_at = operation.started
                    self._deadline = operation.started + self.VALID
                    self._renew_at = operation.started + self.RENEW
            self._state_pending = True
            while True:
                if self.renew_due():
                    self.renew()  # Repeated fence races must not outlive the lease.
                current = self._read("state")
                if current is None:
                    raise InvalidState()
                self._not_a_late_setup(current.body)
                envelope, raw = _decode(current.body)
                if "state" in self._ops:
                    _, raw = _decode(self._ops["state"].body)
                elif envelope["epoch"] >= self.epoch:
                    self._fence()
                result, _ = self._write("state", self._body(raw), current.etag)
                if not isinstance(result, Lost):
                    break
                self._classify_lost("state")
            self._state_etag = result.etag
            try:
                with closing(sqlite3.connect(":memory:")) as source, closing(_connection(database, create=True)) as target:
                    source.deserialize(raw)
                    source.backup(target)
            except Exception:
                self._fenced_reason = "restore"
                self._fenced = True
                raise InvalidState() from None
            # Finish any renewal already in flight before the last policy read;
            # no lease PUT may race between that read and publishing ownership.
            with self._lock("lease"):
                self._confirm_state_bucket()
                self._loaded = True
                self._state_pending = False
                return self.may_start()

    def _hindrance(self, now):
        """The first reason why nothing may start now, or None. What doesn't end by itself comes first."""
        stale = self._refresh_versioning_age(now)
        for name, holds in (("fenced", self._fenced), ("releasing", self._releasing),
                            ("versioning", self._versioning_blocked), ("versioning_stale", stale),
                            ("not_loaded", not self._loaded), ("state_pending", self._state_pending),
                            ("lease_pending", self._lease_pending), ("deadline", now >= self._deadline)):
            if holds:
                return name
        return None

    def _may_start(self, now):
        return self._hindrance(now) is None

    def hindrance(self):
        """may_start(), but with the name of what is in the way (None: nothing is)."""
        return self._hindrance(self.clock())

    def start_fields(self):
        """What the start gates look at, for the log: flags and seconds, no names and no content."""
        now, confirmed = self.clock(), self._confirmed_at
        return dict(state_pending=self._state_pending, lease_pending=self._lease_pending, fenced=self._fenced,
                    releasing=self._releasing, versioning=self.versioning_status,
                    versioning_blocked=self._versioning_blocked, versioning_stale=self._versioning_stale,
                    valid_for=round(self._deadline - now, 1) if self._deadline else 0,
                    renewed_ago=None if confirmed is None else round(now - confirmed, 1))

    def may_start(self):
        now = self.clock()
        self._schedule_versioning_check(now)
        return self._may_start(now)

    def renew_due(self):
        return self.clock() >= self._renew_at

    def renew(self):
        self._schedule_versioning_check()
        with self._lock("lease"):
            self._alive()
            if self._lease_etag is None or self._releasing:
                raise Away()
            result, operation = self._write("lease", self._body(), self._lease_etag)
            if isinstance(result, Lost):
                self._classify_lost("lease")
            self._lease_etag = result.etag
            self._confirmed_at = operation.started
            self._deadline = operation.started + self.VALID
            self._renew_at = operation.started + self.RENEW

    def save(self, database):
        """Queue committed changes; the writer opens its own connection to snapshot."""
        with self._condition:
            self._alive()
            if not self._loaded:
                raise Away()
            self._sequence += 1
            sequence = self._sequence
            self._wanted = (sequence, database)
            self._condition.notify_all()
            while self._saving:
                self._condition.wait()
                self._alive()
                if self._confirmed >= sequence:
                    return self._receipt
                if self._failure:
                    raise Away()
            self._saving, self._failure = True, False
        try:
            with self._lock("state"):
                while True:
                    self._alive()
                    # Fix the answered prefix BEFORE snapshot. Every prefix
                    # caller committed before queueing; later commits may join.
                    with self._condition:
                        target, source = self._wanted
                    body = self._body(_snapshot(source))
                    result, operation = self._write("state", body, self._state_etag)
                    if isinstance(result, Lost):
                        self._classify_lost("state")
                    with self._condition:
                        self._state_etag = result.etag
                        if operation.body != body:
                            continue  # Resolve retained old save, then snapshot anew.
                        self._confirmed = target
                        self._receipt = Receipt(self, self.epoch, operation.started, target)
                        self._state_pending = False
                        self._condition.notify_all()
                        return self._receipt  # A waiter writes the later queue.
        except BaseException:
            self._failure = True
            self._state_pending = True
            raise
        finally:
            with self._condition:
                self._saving = False
                self._condition.notify_all()

    def may_start_apply(self, receipt):
        # One sample: no extra timing margin between lease and receipt checks.
        # The caller's pause budget includes preemption after this sample.
        now = self.clock()
        self._schedule_versioning_check(now)
        return (isinstance(receipt, Receipt) and receipt.owner is self
                and receipt.epoch == self.epoch and self._may_start(now)
                and 0 <= now - receipt.started <= self.START_WINDOW)

    def release(self):
        """Caller finishes jobs and confirms their saves before release."""
        with self._lock("lease"):
            self._alive()
            self._deadline, self._releasing = 0, True
            while True:
                result, operation = self._write("lease", self._body(released=True), self._lease_etag)
                if isinstance(result, Lost):
                    self._classify_lost("lease")
                self._lease_etag = result.etag
                if _json(operation.body)["released"]:
                    break
            self._fenced = True

    def _record(self, key, body):
        with self._lock(key):
            if not isinstance(body, bytes) or (key in self._records and self._records[key] != body):
                raise InvalidState()
            self._records[key] = body
            versions = self._versions(key)
            current = next((item for item in versions if not item.delete_marker), None)
            # An unversioned uncertain save still goes through retry(): only
            # its own metadata id confirms that write, not merely equal text.
            if current is None or (key in self._ops and current.version_id == "null"):
                self._write(key, body)
                versions = self._versions(key)
                current = next((item for item in versions if not item.delete_marker), None)
            if current is None or current.body != body:
                raise InvalidState()
            self._ops.pop(key, None)
            del self._records[key]

    @staticmethod
    def _id(value):
        if not isinstance(value, str) or not value or any(
                character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for character in value):
            raise InvalidState()
        return value

    def write_run(self, run_id, body):
        self._record("runs/" + self._id(run_id), body)

    @classmethod
    def _followup_id(cls, value):
        # Numeric module callers and independently generated service IDs coexist.
        if type(value) is int and value >= 0:
            return str(value)
        identifier = cls._id(value)
        if identifier.startswith("-") and identifier[1:].isdecimal():
            raise InvalidState()
        return identifier

    def write_followup(self, run_id, followup_id, body):
        self._record(f"followups/{self._id(run_id)}/{self._followup_id(followup_id)}", body)

    def forget_record(self, key):
        """Forget one run/follow-up's unsaved local write by its object key.

        Accepts runs/<id> or followups/<id>/<number-or-id>. Idempotent;
        never deletes remote data or discards ownership writes. An unresolved
        write that is forgotten may still land: writes are create-only, so this
        cannot replace an existing immutable result. The caller owns retention
        and must also forget its own copy to bound total unsaved-record memory.
        """
        parts = key.split("/") if isinstance(key, str) else []
        if len(parts) == 2 and parts[0] == "runs":
            self._id(parts[1])
        elif len(parts) == 3 and parts[0] == "followups":
            self._id(parts[1])
            self._followup_id(parts[2])
        else:
            raise InvalidState()
        with self._lock(key):
            self._records.pop(key, None)
            self._ops.pop(key, None)

    def flush_results(self):
        failed = None
        for key in list(self._records):
            with self._lock(key):
                # A forgetter may have won this key while earlier keys flushed.
                # Never resurrect its stale body from a pre-lock snapshot.
                if key not in self._records:
                    continue
                try:
                    self._record(key, self._records[key])
                except InvalidState as error:
                    failed = error
                except Away:
                    # Unreachable, or a refusal for good (too large): the others go first next time.
                    self._records[key] = self._records.pop(key)
                    raise
        if failed:
            raise failed

    def _versions(self, key):
        try:
            return self.run_store.versions(key)
        except StoreError:
            raise Away() from None

    def read_run(self, run_id):
        versions = self._versions("runs/" + self._id(run_id))
        records = [item for item in versions if not item.delete_marker]
        return RunRecord(records[0].body, len(records), any(
            item.delete_marker for item in versions)) if records else None

    def read_followups(self, run_id):
        """Oldest surviving versions, ordered by independently unique object id."""
        prefix = "followups/" + self._id(run_id) + "/"
        try:
            keys = self.run_store.list(prefix)
        except StoreError:
            raise Away() from None
        result = []
        for key in sorted(set(keys)):
            identifier = key.removeprefix(prefix)
            if not key.startswith(prefix) or "/" in identifier:
                raise InvalidState()
            self._id(identifier)
            versions = self._versions(key)
            records = [item for item in versions if not item.delete_marker]
            if records:
                result.append((identifier, records[0].body, len(records),
                               any(item.delete_marker for item in versions)))
        return result

    def save_result(self, run_id, body, database):
        self.write_run(run_id, body)
        return self.save(database)
