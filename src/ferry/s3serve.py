"""S3-backed service ownership and synchronous mutation persistence.

SQLite is a private, disposable working copy. Only S3State confirms durability;
no caller receives a successful mutation return before its snapshot is saved.
Renewal uses a separate thread and never takes the mutation/snapshot mutex.
"""
from contextlib import contextmanager
from functools import wraps
import logging
import math
import json
import time
import sqlite3
from pathlib import Path
import tempfile
import threading
import uuid
import queue

from .s3store import StoreError, Undecided, Written

from .runner import RunNotStarted
from .locks import SQLiteLocks
from .s3state import Away, Fenced, InvalidState, S3State, UnsafeStateBucket
from .s3store import S3Store
from .state import SQLiteState

log = logging.getLogger(__name__)


class PrefixedStore:
    """Namespace object operations while retaining transport save identities."""
    def __init__(self, store, prefix):
        self.store = store
        self.prefix = prefix.strip('/')

    def key(self, key):
        return f'{self.prefix}/{key}' if self.prefix else key

    def get(self, key):
        return self.store.get(self.key(key))

    def create(self, key, body):
        return self.store.create(self.key(key), body)

    def add(self, key, body):
        return self.store.add(self.key(key), body)

    def replace(self, key, body, etag):
        return self.store.replace(self.key(key), body, etag)

    def list(self, prefix):
        start = len(self.key(''))
        return [key[start:] for key in self.store.list(self.key(prefix))]

    def versions(self, key):
        return self.store.versions(self.key(key))

    def retry(self, save):
        return self.store.retry(save)

    def probe(self):
        return self.store.probe()

    def object_lock(self):
        return self.store.object_lock()

    def versioning(self):
        return self.store.versioning()


class S3Credentials:
    """Only the two S3 secrets rotate; callers never wait for OpenBao refresh."""
    def __init__(self, secret, *, clock=time.monotonic):
        self.secret = secret
        self.clock = clock
        self.mutex = threading.Lock()
        self.last_attempt = float('-inf')
        self.refreshing = False
        self.values = self.load()

    def load(self):
        access = self.secret('_FERRY_UNUSED_S3_ACCESS_FILE', 'FERRY_S3_ACCESS_KEY_ID', 'FERRY_S3_ACCESS_KEY_ID_OPENBAO')
        key = self.secret('_FERRY_UNUSED_S3_SECRET_FILE', 'FERRY_S3_SECRET_KEY', 'FERRY_S3_SECRET_KEY_OPENBAO')
        if not access or not key:
            raise ValueError('S3 mode requires FERRY_S3_ACCESS_KEY_ID and FERRY_S3_SECRET_KEY (or _OPENBAO)')
        return access(), key(), None

    def __call__(self):
        with self.mutex:
            return self.values

    def denied(self):
        with self.mutex:
            now = self.clock()
            if self.refreshing or now - self.last_attempt < 60:
                return
            self.last_attempt = now
            self.refreshing = True
        try:
            threading.Thread(target=self._refresh, name='ferry-s3-keys', daemon=True).start()
        except RuntimeError:
            with self.mutex:
                self.refreshing = False

    def _refresh(self):
        try:
            values = self.load()
        except BaseException:
            # Secret-loading errors may contain values; do not emit their text or traceback.
            log.warning('S3 key refresh failed; new work stays subject to S3 admission')
        else:
            with self.mutex:
                self.values = values
        finally:
            with self.mutex:
                self.refreshing = False


class RefreshingS3Store(S3Store):
    """Observe authentication failures without replacing an unresolved Save."""
    def _request(self, *args, **kwargs):
        response = super()._request(*args, **kwargs)
        from .s3store import error_code
        status, _, body = response
        if status in (401, 403) or (status >= 300 and error_code(body) in {
                'AccessDenied', 'InvalidAccessKeyId', 'SignatureDoesNotMatch', 'ExpiredToken'}):
            self.credentials.denied()
        return response



def configured(env, secret):
    """Validate settings before constructing any local service stores."""
    for old, new in (('FERRY_S3_ACCESS_KEY', 'FERRY_S3_ACCESS_KEY_ID'),
                     ('FERRY_S3_ACCESS_KEY_OPENBAO', 'FERRY_S3_ACCESS_KEY_ID_OPENBAO')):
        if env(old) is not None:
            raise ValueError(f'{old} is not supported; use {new}')
    if not env('FERRY_S3_ENDPOINT'):
        return None
    for name in ('FERRY_LOCK_DB', 'FERRY_AUDIT_DB'):
        path = env(name)
        if path is None:
            continue
        if Path(path).exists() or Path(path).is_symlink():
            raise ValueError(f'S3 mode: old local state at {name}={path} will not be used; '
                             'unset the setting or move the file away')
        log.info("S3 mode: %s has no effect (no local state exists)", name)
    try:
        positive = float(env('FERRY_JOB_TIMEOUT_MINUTES', '0'))
        import math
        if not math.isfinite(positive) or positive <= 0:
            raise ValueError
    except ValueError:
        raise ValueError('S3 mode requires positive FERRY_JOB_TIMEOUT_MINUTES') from None
    bucket = env('FERRY_S3_STATE_BUCKET')
    if not bucket:
        raise ValueError('S3 mode requires FERRY_S3_STATE_BUCKET')
    credentials = S3Credentials(secret)
    def store(name):
        transport = RefreshingS3Store(env('FERRY_S3_ENDPOINT'), name, credentials,
                            region=env('FERRY_S3_REGION', 'us-east-1'), ca_file=env('FERRY_S3_CA_FILE'))
        return PrefixedStore(transport, env('FERRY_S3_PREFIX', ''))
    return S3State(store(bucket), store(env('FERRY_S3_AUDIT_BUCKET', bucket)))


def read_switches(store):
    """Read the independent operator object; absence means both switches are on."""
    obj = store.get('switches')
    if obj is None:
        return {name: {'on': True, 'reason': '', 'time': 0} for name in ('apply', 'autoplan')}, None
    try:
        value = json.loads(obj.body)
        if type(value.get('version')) is not int or value['version'] != 1:
            raise ValueError
        result = {}
        for name in ('apply', 'autoplan'):
            item = value[name]
            if (type(item['on']) is not bool or not isinstance(item['reason'], str)
                    or type(item['time']) not in (int, float)
                    or not math.isfinite(item['time'])):
                raise ValueError
            result[name] = item
        return result, obj.etag
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise StoreError('S3 switches invalid') from None


def write_switch(store, name, on, reason):
    """CAS against other operators, retaining the exact identity of uncertain writes."""
    for conflict in range(10):
        switches, etag = read_switches(store)
        switches[name] = {'on': on, 'reason': reason, 'time': time.time()}
        body = json.dumps(dict(version=1, writer=uuid.uuid4().hex, **switches),
                          sort_keys=True, separators=(',', ':')).encode()
        try:
            result = store.create('switches', body) if etag is None else store.replace('switches', body, etag)
        except Undecided as error:
            for retry in range(3):
                try:
                    result = store.retry(error.save)
                    break
                except Undecided as pending:
                    error = pending
            else:
                raise StoreError('S3 switch save unconfirmed') from None
        if isinstance(result, Written):
            return
    raise StoreError('S3 switches changed concurrently; retry the command')


def durable(method):
    """Wrap one row-changing operation, including nested inherited mutations."""
    @wraps(method)
    def invoke(self, *args, **kwargs):
        with self.persistence.mutation():
            return method(self, *args, **kwargs)
    return invoke


def mutations(*names):
    """Keep the persisted API explicit and reviewable in one place per store."""
    def decorate(cls):
        for name in names:
            setattr(cls, name, durable(getattr(cls, name)))
        return cls
    return decorate


@mutations('safety_put', 'safety_drop', 'safety_drop_change', 'block_put', 'block_release',
           'forget', 'saw_head', 'saw_pusher', 'record_job', 'open_job', 'update_job',
           'defer_put', 'defer_drop', 'applied_put')
class S3ServiceState(SQLiteState):
    def __init__(self, persistence, history):
        self.persistence = persistence
        super().__init__(persistence.path, history, deferred=True)

    def first_sight(self, keys, now):
        persistence = self.persistence
        with persistence._mutation_lock():
            if not persistence.accepting():
                raise Away()
            first = SQLiteState.first_sight(self, keys, now)
            if not first:
                return False  # A duplicate changed no rows and owns no keys to undo.
            try:
                persistence.persist()
            except (Away, Fenced):
                persistence.forget_local(keys)
                raise
            return True

    def claim(self):
        return self.persistence.claim()

    def release_claim(self):
        self.persistence.release()


@mutations('release', 'release_all')
class S3ServiceLocks(SQLiteLocks):
    def __init__(self, persistence, owner):
        self.persistence = persistence
        super().__init__(persistence.path, owner=owner)

    def try_acquire(self, lock):
        """A lock whose own save fails is taken back: the caller never got it, so nobody would release it."""
        persistence, taken = self.persistence, False
        with persistence._mutation_lock():
            try:
                with persistence.mutation():
                    held = super().try_acquire(lock)
                    taken = held is None
                return held
            except Away:
                if taken:
                    # Here only; the next save says so in S3. If S3 has the lock after all and this copy ends
                    # now, the next one finds it, and takes a scheduled one for a run that may still go on.
                    super().release(lock.key, lock.holder)
                raise


# What keeps a start from happening, by the field that says so: whether it ends by itself, and an operator's words.
HINDRANCES = {
    "failure": (False, "this copy of ferry lost its ownership in S3"),
    "claimed": (False, "this copy of ferry is a standby"),
    "denied": (False, "S3 refuses ferry's key"),
    "keeps_versions": (False, "S3 seems to keep versions in the state bucket"),
    "fenced": (False, "this copy of ferry lost its ownership in S3"),
    "releasing": (False, "ferry is stopping"),
    "versioning": (False, "versioning was turned on in the state bucket"),
    "versioning_stale": (False, "S3 hasn't confirmed for five minutes that the state bucket keeps no versions"),
    "not_loaded": (False, "this copy of ferry is a standby"),
    "switches": (True, "the operator switches in S3 haven't been read yet"),
    "unavailable": (True, "S3 didn't answer, or didn't take a save"),
    "state_pending": (True, "ferry's state is still being saved to S3"),
    "lease_pending": (True, "ferry's lease is still being renewed in S3"),
    "deadline": (True, "S3 hasn't confirmed ferry's lease lately"),
}
UNDER_WAY = ("state_pending", "lease_pending")


class Persistence:
    """One ordered mutation/save section; lease renewal is deliberately independent."""
    SWITCH_POLL = 5
    # How long a start waits for what ends by itself. A save or a renewal under way is through in seconds. After
    # a failed one the next renewal comes within 10 (S3State.RENEW), and the recovery and its save need a few
    # more. The lease covers starts for 40 seconds, and it goes on being renewed meanwhile.
    START_WAIT = 15
    def __init__(self, remote, *, history=200):
        self.remote = remote
        # Never under FERRY_WORKDIR: an executor may write there. mkdtemp is 0700.
        self.directory = tempfile.TemporaryDirectory(prefix='ferry-s3-private-', dir='/tmp')
        self.path = Path(self.directory.name) / 'state.sqlite'
        self.mutex = threading.RLock()
        self.local = threading.local()
        self.stop = threading.Event()
        self.renewal = None
        self.recovery = None
        self.switch_thread = None
        self.lifetime = None
        self.failure_note = None
        self.switch_mutex = threading.Lock()
        self.switch_values = None
        self.dirty = False
        self.audit_store = None
        self.forgotten = queue.SimpleQueue()
        self.rollback_lock = threading.Lock()
        self.rollback_requested = self.rollback_applied = self.rollback_saved = 0
        self.unavailable = False
        self.away_reason = None  # of the last Away, while unavailable
        self.questions = []  # of the starts that wait for a save to be through
        self.scan_mutex = threading.Lock()
        self.scan_requested = 1
        self.scan_completed = 0
        self.was_ready = False
        self.completing = threading.Event()
        self.pause = lambda: time.sleep(1)
        self.claimed = False
        self.receipt = None
        self.failure = None
        self.old_jobs = set()
        self.state = S3ServiceState(self, history)
        self.locks = S3ServiceLocks(self, self.state)

    @contextmanager
    def intake(self):
        """Code-host responses have an eight-second total storage-wait budget."""
        previous = getattr(self.local, 'intake_deadline', None)
        self.local.intake_deadline = time.monotonic() + 8
        try:
            yield
        finally:
            self.local.intake_deadline = previous

    def _mutation_lock(self):
        return self.wait_lock(self.mutex)

    @contextmanager
    def wait_lock(self, lock):
        deadline = getattr(self.local, 'intake_deadline', None)
        if deadline is None:
            lock.acquire()
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not lock.acquire(timeout=max(0, remaining)):
                self.away()
                raise Away()
        try:
            yield
        finally:
            lock.release()

    def _save(self):
        deadline = getattr(self.local, 'intake_deadline', None)
        if deadline is None:
            return self.remote.save(self.path)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Away()
        done = threading.Event()
        result = {}
        def save():
            try:
                result['receipt'] = self.remote.save(self.path)
            except BaseException as error:
                result['error'] = error
                if isinstance(error, Fenced):
                    self.failure = error
            finally:
                done.set()
        # The module retains every unresolved Save identity. A timed-out caller
        # never confirms it; recovery later flushes rollback keys and saves again.
        threading.Thread(target=save, name='ferry-s3-intake-save', daemon=True).start()
        if not done.wait(remaining):
            raise Away()
        if 'error' in result:
            raise result['error']
        return result['receipt']

    @contextmanager
    def mutation(self):
        with self._mutation_lock():
            if self.failure:
                raise self.failure
            depth = getattr(self.local, 'depth', 0)
            self.local.depth = depth + 1
            try:
                yield
                if depth == 0:
                    try:
                        self.persist()
                    except Away:
                        if not getattr(self.local, "refused_start", False):
                            raise
            finally:
                self.local.depth = depth

    def persist_later(self):
        """Page bookkeeping is not an acknowledgement; the recovery worker saves it."""
        with self.mutex:
            self.dirty = True

    def finishing(self):
        """From here on this thread only says how something ended: each of its saves waits until S3 has it.

        A failed save must not turn a result into an error, or end the thread. The wait is bounded: without a
        renewal the lease is over after a minute, and then `failure` ends it.
        """
        self.local.finished = True

    def persist(self):
        if getattr(self.local, "finished", False):
            return self.retry(self._persist, waiting=getattr(self.local, "waiting", None))
        return self._persist()

    def _persist(self):
        with self._mutation_lock():
            if self.failure:
                raise self.failure
            self._flush_forgotten()
            ticket = self.rollback_applied
            self.dirty = True
            try:
                self.receipt = self._save()
            except Away as error:
                self.away(error.reason)
                raise
            except Fenced as error:
                self.failure = error
                raise
            if self.failure:
                raise self.failure
            with self.rollback_lock:
                self.rollback_saved = max(self.rollback_saved, ticket)
                self.dirty = self.rollback_requested != self.rollback_saved
            self._answer()
            return self.receipt

    def operator_connection(self):
        """Persist every committed operator DML path, including failed-start cleanup."""
        persistence = self
        class Connection(sqlite3.Connection):
            def close(self):
                changed = self.total_changes > 0
                super().close()
                if changed:
                    persistence.persist()
        return sqlite3.connect(self.path, timeout=30, isolation_level=None, factory=Connection)

    def initialize(self):
        # Schema setup is allowed only in this explicit create-only operation.
        self.state._claim = True
        try:
            self.remote.probe()
            if self.remote.store.get('lease') is not None or self.remote.store.get('state') is not None:
                raise ValueError('S3 initialization refuses existing lease or state')
            self.state.initialize()
            self.locks.initialize()
            self.remote.initialize(self.path)
        finally:
            self.state._claim = None
            self.directory.cleanup()

    def claim(self):
        if self.failure:
            raise self.failure
        if self.claimed:
            return self.remote.may_start()
        if self.renewal is None:
            self.renewal = threading.Thread(target=self._renew, name='ferry-s3-renew', daemon=True)
            self.renewal.start()
            self.lifetime = threading.Thread(target=self._lifetime, name='ferry-s3-lifetime', daemon=True)
            self.lifetime.start()
            self.recovery = threading.Thread(target=self._recover, name="ferry-s3-recover", daemon=True)
            self.recovery.start()
        try:
            acquired = self.remote.acquire(self.path)
        except Fenced as error:
            if error.reason == 'takeover' and self.remote.confirmed_at is None and not self.claimed:
                # Losing a conditional lease race is normal for a copy that never owned it.
                old = self.remote
                self.remote = S3State(old.store, old.run_store, clock=old.clock)
                self.unavailable = False
                log.info('another standby claimed S3 ownership; continuing to wait')
                return False
            self.failure = error
            raise
        except InvalidState as error:
            self.failure = error
            raise ValueError('S3 state missing or invalid; for a new installation run ferry s3-init') from None
        if acquired:
            self.state._claim = True
            self.claimed = True
            try:
                self.refresh_switches()
            except StoreError:
                pass
            self.switch_thread = threading.Thread(target=self._switch_poll, name='ferry-s3-switches', daemon=True)
            self.switch_thread.start()
        return acquired

    def refresh_switches(self):
        with self.switch_mutex:
            values, _ = read_switches(self.remote.store)
            self.switch_values = values
            return values

    def _switch_poll(self):
        while not self.stop.wait(self.SWITCH_POLL):
            try:
                self.refresh_switches()
            except StoreError:
                pass  # Cached values remain useful; every apply still requires a fresh read.

    def _lifetime(self):
        """A hanging gateway cannot hide expiry, including during claim recovery."""
        while not self.stop.wait(.2):
            if self.failure:
                return
            if self.remote.lease_over():
                self.failure_note = 'lease maximum lifetime passed without a confirmed renewal'
                self.failure = Fenced()
                return

    def _renew(self):
        while not self.stop.wait(1):
            try:
                # acquire may already hold the lease while restoring a slow snapshot.
                if self.remote.confirmed_at is not None and self.remote.renew_due():
                    self.remote.renew()
            except Away as error:
                self.away(error.reason)
                continue
            except (Fenced, InvalidState) as error:
                self.failure = error
                return

    def away(self, reason="unavailable"):
        with self.rollback_lock:
            changed = not self.unavailable
            self.unavailable, self.away_reason = True, reason
        if changed:
            log.warning("S3 unavailable: new work refused; completed results wait for storage")
        self.observe_ready(False)

    def _recover(self):
        """Repair dirty snapshots off the renewal thread: a hanging PUT cannot delay renewal."""
        while not self.stop.wait(1):
            if self.failure:
                return
            if not self.claimed:
                continue
            try:
                with self.mutex:
                    self._flush_forgotten()
                    if self.dirty:
                        self.persist()
                    with self.rollback_lock:
                        recovered = (self.unavailable and self.rollback_requested == self.rollback_saved
                                     and not self.completing.is_set() and self.remote.may_start())
                        if recovered:
                            self.unavailable, self.away_reason = False, None
                    if recovered:
                        self.request_scan()
                        log.info("S3 available: durable state recovered; open-change scan pending")
                self.ready()
                # Last, so that an audit record the store refuses can't keep the state unsaved and the intake
                # closed. Outside the mutex: audit writers take their own lock first, then this one.
                if self.audit_store is not None:
                    self.audit_store.flush()
            except Away:
                continue
            except (Fenced, InvalidState) as error:
                self.failure = error
                return

    def retry(self, operation, *, waiting=None):
        """Keep exact unresolved operations; only callers holding a completed result may wait."""
        started = self.remote.clock()
        notified = False
        while True:
            try:
                return operation()
            except Away as error:
                self.away(error.reason)
                if waiting and not notified and self.remote.clock() - started >= 60:
                    notified = True
                    waiting()
                self.pause()
            except Fenced as error:
                self.failure = error
                raise

    def finish(self, row, result, *, waiting=None, before_state=None):
        """Archive immutable dispatch evidence before changing state or publishing a result.

        Dispatch ids are independent of W2's audit ids. The compact evidence contains no
        output/events/secrets; full reports remain the audit adapter's responsibility.
        """
        self.completing.set()
        self.local.finished = True
        self.local.waiting = waiting
        try:
            body = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
            self.retry(lambda: self.remote.write_run(row["run_id"], body), waiting=waiting)
            if self.failure:
                raise self.failure
            if before_state:
                self.retry(before_state, waiting=waiting)
            else:
                self.retry(lambda: self.state.safety_put("result", row["run_id"], row), waiting=waiting)
        finally:
            self.completing.clear()

    def _flush_forgotten(self):
        while not self.forgotten.empty():
            ticket, keys = self.forgotten.get_nowait()
            SQLiteState.forget(self.state, keys)
            self.rollback_applied = ticket
            self.dirty = True

    def forget_local(self, keys):
        # Rollback must not wait behind the same hung snapshot that caused 503.
        # Recovery flushes this queue before admission can reopen.
        with self.rollback_lock:
            self.rollback_requested += 1
            self.forgotten.put((self.rollback_requested, keys))
            self.unavailable = True
            self.dirty = True
        if self.mutex.acquire(blocking=False):
            try:
                self._flush_forgotten()
            finally:
                self.mutex.release()

    def recovered(self, service):
        """Remember old jobs before recovery; a different node's executor proves nothing."""
        self.old_jobs = {row['id'] for row in self.state.unfinished_jobs()}
        # Per-inventory running evidence is recovered into blocks before admission.
        # Unfinished plans and unrelated inventories do not need a global delay.
        self.persist()

    def hindrance(self):
        """The first reason why nothing may start here now, as a key of HINDRANCES, or None."""
        if self.failure:
            return "failure"
        if not self.claimed:
            return "claimed"
        if self.unavailable:  # before the flags that the same failure leaves behind
            found = {"denied": "denied", "versioning": "keeps_versions"}.get(self.away_reason, "unavailable")
            own = self.remote.hindrance()
            return own if own and not HINDRANCES[own][0] else found
        if self.switch_values is None:
            return "switches"
        return None if self.remote.may_start() else self.remote.hindrance() or "deadline"

    def _refuse(self, name, waited, words=None):
        """The change or the operator hears which reason it was; the log has the fields behind it."""
        if not words:
            words = HINDRANCES[name][1] if name != "failure" or not self.failure_note else (
                f"ferry's lease in S3 ran out: no renewal was confirmed for {self.remote.LENGTH} seconds")
        log.warning("start refused: %s (%s) after %.1f s; %s", words, name, waited, dict(
            unavailable=self.unavailable, away=self.away_reason if self.unavailable else None, dirty=self.dirty,
            failure=type(self.failure).__name__ if self.failure else None, **self.remote.start_fields()))
        raise RunNotStarted(f"{words}{f' (waited {waited:.0f} seconds)' if waited >= 1 else ''}; nothing started")

    def _comes_true(self, question, seconds):
        """Whether question() is true within `seconds`; no lock is held meanwhile. Who ends a save asks it too
        (_answer): with one webhook after the other the next save begins within a millisecond, and a look now
        and then would hardly ever hit the gap."""
        asked = (question, threading.Event())
        end = time.monotonic() + seconds
        self.questions.append(asked)
        try:
            while not question():
                if asked[1].wait(max(0, min(.05, end - time.monotonic()))):
                    return True
                if time.monotonic() >= end:
                    return False
            return True
        finally:
            self.questions.remove(asked)

    def _answer(self):
        """A save is through and the next one can't have begun: the caller has the mutex."""
        for question, true in tuple(self.questions):
            if question():
                true.set()

    def require_ready(self, *, halted=None, end=None):
        """Return when something may start here; else RunNotStarted.

        What ends by itself is waited for, at most START_WAIT seconds (or until `end`, on time.monotonic).
        What doesn't is refused at once, also in the middle of a wait: `halted()` answers why nothing may start
        any more, without asking S3. No lock is held meanwhile, and the caller has none of ferry's either: the
        threads that save, renew and recover need them, and only they talk to S3.
        """
        began = time.monotonic()
        end = min(began + self.START_WAIT, end if end is not None else math.inf)
        found = first = self.hindrance()
        while found:
            waited = time.monotonic() - began
            off = halted() if halted else None
            if off:
                self._refuse(found, waited, off)
            if not HINDRANCES[found][0] or time.monotonic() >= end:
                self._refuse(found, waited)
            if self._comes_true(lambda: self.hindrance() is None, min(.2, end - time.monotonic())):
                break
            found = self.hindrance()
        waited = time.monotonic() - began
        if waited >= 1:
            log.info("a start waited %.1f s: %s (%s)", waited, HINDRANCES[first][1], first)

    def _covers(self, receipt, halted):
        """Whether an apply may start on this receipt. A save or a renewal under way hides the answer until it
        is through, so ask again then, while the receipt is young enough."""
        while not self.remote.may_start_apply(receipt):
            if (self.failure or self.unavailable or self.remote.hindrance() not in UNDER_WAY or halted and halted()
                    or self.remote.clock() - receipt.started > self.remote.START_WINDOW):
                return False
            if self._comes_true(lambda: self.remote.may_start_apply(receipt), .2):
                break
        return True

    def start(self, request, execution=None, *, refusal, halted=None, end=None):
        """Guard the exact running snapshot immediately before dispatch, at most three saves.

        `refusal()` reads the operator's switches anew and answers why applies are off, or None. It's asked in
        every round and before the receipt is judged: a slow read then costs the receipt, never the check. As
        the receipt is always older than that look, the look is never older than START_WINDOW at the start.
        """
        if request.check:
            self.require_ready(halted=halted, end=end)
            return
        if not execution or "receipt" not in execution:
            raise RunNotStarted("apply has no saved running evidence")
        receipt = execution["receipt"]
        began = time.monotonic()
        end = min(began + self.START_WAIT, end if end is not None else math.inf)
        for attempt in range(3):
            if self.failure:
                raise self.failure
            off = refusal()
            if off:
                raise RunNotStarted(off)
            if self._covers(receipt, halted):
                # The executor shares this machine's clock, not a remote wall clock.
                request.latest_start = receipt.started + self.remote.START_WINDOW
                return
            if attempt == 2 or attempt and time.monotonic() >= end:
                break
            receipt = self._new_receipt(halted, end)
        if self.failure:
            raise self.failure
        found = self.hindrance()
        self._refuse(found or "receipt", time.monotonic() - began, None if found else (
            f"S3 is too slow: a save and a look at the switches took more than {self.remote.START_WINDOW} seconds"))

    def _new_receipt(self, halted, end):
        """A renewal and a save for the next round. After one that failed, the background threads mend it."""
        while True:
            found, off = self.hindrance(), halted() if halted else None
            if self.failure:
                raise self.failure
            if off or found and not HINDRANCES[found][0]:
                self._refuse(found or "receipt", 0, off)
            if found in UNDER_WAY:  # else this thread would stand behind a request that hangs, deaf to a stop
                self._wait_in_round(halted, end)
            try:
                self.remote.renew()
                return self.persist()
            except Away as error:
                self.away(error.reason)
            self._wait_in_round(halted, end)

    def _wait_in_round(self, halted, end):
        try:
            self.require_ready(halted=halted, end=end)
        except RunNotStarted:
            if self.failure:  # a fenced owner says so, and leaves its running evidence to the next one
                raise self.failure from None
            raise

    def request_scan(self):
        with self.scan_mutex:
            self.scan_requested += 1

    @property
    def scan_pending(self):
        with self.scan_mutex:
            return self.scan_requested > self.scan_completed

    @scan_pending.setter
    def scan_pending(self, pending):
        # Compatibility for callers explicitly resetting an idle coordinator.
        if pending:
            self.request_scan()
        else:
            self.scanned(self.scan_requested)

    def scan_ticket(self):
        with self.scan_mutex:
            return self.scan_requested

    def scanned(self, ticket):
        with self.scan_mutex:
            self.scan_completed = max(self.scan_completed, ticket)

    def observe_ready(self, ready):
        with self.scan_mutex:
            if ready and not self.was_ready:
                self.scan_requested += 1
            self.was_ready = bool(ready)
        return ready

    def accepting(self):
        """Admission tolerates an in-flight save, but never an expired own lease."""
        confirmed = self.remote.confirmed_at
        with self.rollback_lock:
            return bool(self.claimed and self.switch_values is not None and not self.failure
                        and not self.unavailable and self.rollback_requested == self.rollback_saved
                        and not self.remote.versioning_blocked and confirmed is not None
                        and self.remote.clock() - confirmed < self.remote.VALID)

    def ready(self):
        return self.observe_ready(self.hindrance() is None)

    def release(self):
        try:
            if self.claimed and not self.failure:
                # With the store away, a stop waits for the last save and the release, at most until the lease
                # is over: another copy can work from then on, and the process has to end.
                self.finishing()
                self.persist()
                self.retry(self.remote.release)
        except (Fenced, InvalidState) as error:
            self.failure = self.failure or error
        finally:
            self.stop.set()
            timeout = .2 if self.failure else 15
            for thread in (self.renewal, self.recovery, self.switch_thread, self.lifetime):
                if thread:
                    thread.join(timeout=timeout)
            self.state._claim = None
            self.directory.cleanup()


def stores(remote, history=200):
    persistence = Persistence(remote, history=history)
    return {'state': persistence.state, 'locks': persistence.locks}
