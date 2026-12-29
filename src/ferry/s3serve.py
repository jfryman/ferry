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

from .s3store import StoreError, Undecided, Written

from .runner import RunNotStarted
from .locks import SQLiteLocks
from .s3state import Away, Fenced, InvalidState, S3State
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


def configured(env, secret):
    """Validate settings before constructing any local service stores."""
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
    access = secret('_FERRY_UNUSED_S3_ACCESS_FILE', 'FERRY_S3_ACCESS_KEY', 'FERRY_S3_ACCESS_KEY_OPENBAO')
    key = secret('_FERRY_UNUSED_S3_SECRET_FILE', 'FERRY_S3_SECRET_KEY', 'FERRY_S3_SECRET_KEY_OPENBAO')
    if not access or not key:
        raise ValueError('S3 mode requires FERRY_S3_ACCESS_KEY and FERRY_S3_SECRET_KEY (or _OPENBAO)')
    credentials = lambda: (access(), key(), None)
    def store(name):
        transport = S3Store(env('FERRY_S3_ENDPOINT'), name, credentials,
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
           'first_sight', 'forget', 'saw_head', 'saw_pusher', 'record_job', 'open_job', 'update_job',
           'defer_put', 'defer_drop', 'applied_put')
class S3ServiceState(SQLiteState):
    def __init__(self, persistence, history):
        self.persistence = persistence
        super().__init__(persistence.path, history, deferred=True)

    def claim(self):
        return self.persistence.claim()

    def release_claim(self):
        self.persistence.release()


@mutations('try_acquire', 'release', 'release_all')
class S3ServiceLocks(SQLiteLocks):
    def __init__(self, persistence, owner):
        self.persistence = persistence
        super().__init__(persistence.path, owner=owner)


class Persistence:
    """One ordered mutation/save section; lease renewal is deliberately independent."""
    SWITCH_POLL = 5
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
        self.switch_mutex = threading.Lock()
        self.switch_values = None
        self.dirty = False
        self.unavailable = False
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
    def mutation(self):
        with self.mutex:
            if self.failure:
                raise self.failure
            depth = getattr(self.local, 'depth', 0)
            self.local.depth = depth + 1
            try:
                yield
                if depth == 0:
                    try:
                        if getattr(self.local, "finished", False):
                            self.retry(self.persist, waiting=getattr(self.local, "waiting", None))
                        else:
                            self.persist()
                    except Away:
                        if not getattr(self.local, "refused_start", False):
                            raise
            finally:
                self.local.depth = depth

    def persist(self):
        with self.mutex:
            if self.failure:
                raise self.failure
            self.dirty = True
            try:
                self.receipt = self.remote.save(self.path)
            except Away:
                self.away()
                raise
            except Fenced as error:
                self.failure = error
                raise
            self.dirty = False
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
            self.recovery = threading.Thread(target=self._recover, name="ferry-s3-recover", daemon=True)
            self.recovery.start()
        try:
            acquired = self.remote.acquire(self.path)
        except InvalidState:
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

    def _renew(self):
        while not self.stop.wait(1):
            try:
                # acquire may already hold the lease while restoring a slow snapshot.
                if self.remote.renew_due():
                    self.remote.renew()
            except Away:
                self.away()
                continue
            except (Fenced, InvalidState) as error:
                self.failure = error
                return

    def away(self):
        if not self.unavailable:
            log.warning("S3 unavailable: new work refused; completed results wait for storage")
        self.unavailable = True
        self.observe_ready(False)

    def _recover(self):
        """Repair dirty snapshots off the renewal thread: a hanging PUT cannot delay renewal."""
        while not self.stop.wait(1):
            if self.failure:
                return
            if not self.claimed:
                continue
            try:
                if self.dirty:
                    self.persist()
                if self.unavailable and not self.completing.is_set() and self.remote.may_start():
                    self.unavailable = False
                    self.request_scan()
                    log.info("S3 available: durable state recovered; open-change scan pending")
                self.ready()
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
            except Away:
                self.away()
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
                before_state()
            self.retry(lambda: self.state.safety_put("result", row["run_id"], row), waiting=waiting)
        finally:
            self.completing.clear()

    def forget_local(self, keys):
        # Even an undecided seen-key PUT may arrive later. Resolve it before saving the
        # key removal; the second delivery is harmless and the scan recovers lost pushes.
        with self.mutex:
            SQLiteState.forget(self.state, keys)
            self.dirty = True

    def recovered(self, service):
        """Remember old jobs before recovery; a different node's executor proves nothing."""
        self.old_jobs = {row['id'] for row in self.state.unfinished_jobs()}
        # Per-inventory running evidence is recovered into blocks before admission.
        # Unfinished plans and unrelated inventories do not need a global delay.
        self.persist()

    def require_ready(self):
        if not self.ready():
            raise RunNotStarted("S3 ownership unavailable; nothing started")

    def start(self, request, execution=None):
        """Guard the exact running snapshot immediately before dispatch, at most three saves."""
        if request.check:
            self.require_ready()
            return
        if not execution or "receipt" not in execution:
            raise RunNotStarted("apply has no saved running evidence")
        receipt = execution["receipt"]
        for attempt in range(3):
            if self.remote.may_start_apply(receipt):
                # The executor shares this machine's clock, not a remote wall clock.
                request.latest_start = receipt.started + self.remote.START_WINDOW
                return
            if attempt < 2:
                try:
                    self.remote.renew()
                    receipt = self.persist()
                except Away:
                    break
        raise RunNotStarted("apply start receipt unavailable; nothing started")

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

    def ready(self):
        return self.observe_ready(self.claimed and self.switch_values is not None
                                  and not self.failure and not self.unavailable
                                  and self.remote.may_start())

    def release(self):
        try:
            if self.claimed and not self.failure:
                self.persist()
                self.remote.release()
        finally:
            self.stop.set()
            if self.renewal:
                self.renewal.join(timeout=15)
            if self.recovery:
                self.recovery.join(timeout=15)
            if self.switch_thread:
                self.switch_thread.join(timeout=15)
            self.state._claim = None
            self.directory.cleanup()


def stores(remote, history=200):
    persistence = Persistence(remote, history=history)
    return {'state': persistence.state, 'locks': persistence.locks}
