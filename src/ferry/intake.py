"""Webhooks between the answer and their job (#93, #137).

The handler checks a delivery without asking the code host anything, saves what it needs of it and answers. One
thread takes ready events in turn: first tries in arrival order, then the least recently tried. It checks who
may do that and whether the head is still the one meant, sends the ack, and queues the job. The code host never
waits for its own API, and comments on a change stay in queue order.

The row goes in one step with the job's first row (state.record_job) or when the event is dealt with, so a killed
ferry finds each answered event in exactly one of the two. What an event was told is saved before it is posted
(`say`): after a restart the reply is repeated only if it isn't on the change, and never decided again.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass

from .vcs.retry import AccessUnavailable, cause, passing, rate_limited, retry_delay

log = logging.getLogger("ferry.intake")

FULL = "queue full, try again later"


@dataclass
class Item:
    id: int  # its row in the state file
    row: dict  # what to do: `do` is plan | close | comment | approvals
    received_ns: int = 0
    again: bool = False  # it was begun before: by a ferry that was stopped, or in a try that failed
    background: bool = False
    queued: bool = False  # its job is in the queue
    restored: bool = False  # an unanswered close needs the restart unlock checks
    tried_at: float = 0  # monotonic end of its last try; 0: not tried yet, so its turn comes first
    ready_at: float = 0  # monotonic delay for retries other than persisted rate limits


class Inbox:
    RETRY_SECONDS = 5.0  # between tries while the code host can't be reached at all
    FULL_SECONDS = 0.2

    def __init__(self, svc):
        self.svc = svc
        self.lock = threading.RLock()  # saving a row and lining it up are one step
        self._items: deque[Item] = deque()
        self._mine: set[int] = set()  # rows this process took: not left over from the last one
        self._spent: dict[int, list[str]] = {}  # dealt with, but the row couldn't be dropped yet
        self._wake = threading.Condition()
        self._thread: threading.Thread | None = None
        self._unread = False

    # ---- the handler's side ----------------------------------------------------------------------

    def put(self, keys: list[str], todos: list[dict], background: bool) -> tuple[int, str]:
        """Save and line up. In the background the answer is out before anything is asked; otherwise it is dealt
        with here, and the answer says how."""
        svc = self.svc
        with self.lock:
            if todos[0]["do"] != "approvals" and svc.jobs.qsize() + self.waiting() >= svc.jobs.maxsize > 0:
                log.warning("queue full (%s jobs): refused a webhook", svc.jobs.maxsize)
                return 503, FULL
            now = svc.clock()
            comment = todos[0].get("key") or ""
            keys = [k for k in keys if k]
            rows = [{**todo, "at": now, "keys": ([*keys, comment] if comment else keys) if n == 0 else []}
                    for n, todo in enumerate(todos)]
            ids = svc.state.intake_put(keys, comment, now, rows)
            if isinstance(ids, str):
                return 200, f"duplicate {ids}"
            items = [Item(i, row, getattr(svc._intake, "t", None) or 0) for i, row in zip(ids, rows)]
            self._mine.update(ids)
            if background:
                self._line_up(items)
                return 202, "received"
        return [self._deal(item, background=False)[1] for item in items][0]

    def waiting(self) -> int:
        """Events that may still become a job."""
        with self._wake:
            return sum(not i.queued and i.row["do"] != "approvals" for i in self._items)

    def took(self, row_id: int) -> bool:
        return row_id in self._mine

    def _line_up(self, items: list[Item]) -> None:
        with self._wake:
            self._items.extend(items)
            self._wake.notify()
        self.start()

    # ---- the thread ------------------------------------------------------------------------------

    def start(self) -> None:
        with self._wake:
            if self.svc.stopping.is_set() or (self._thread is not None and self._thread.is_alive()):
                return  # stopping: the rows are for the next ferry
            self._thread = threading.Thread(target=self._loop, daemon=True, name="ferry-intake")
            self._thread.start()

    def join(self) -> None:
        with self._wake:
            thread = self._thread
            self._wake.notify_all()
        if thread is not None:
            thread.join()

    def recover(self) -> None:
        """At startup: what the last ferry answered and didn't get to. Closes with no earlier event went to recover_unlocks()."""
        try:
            with self.lock:
                left = []
                for i, row in self.svc.state.intake_rows():
                    if i in self._mine:
                        continue
                    self._mine.add(i)
                    if "drop_forget" in row:
                        self._spent[i] = row["drop_forget"]
                    else:
                        left.append(Item(i, row, again=True, restored=True))
                self._unread = False
                with self._wake:
                    self._items.extendleft(reversed(left))  # they came before anything this ferry took
                    self._wake.notify()
        except Exception:
            log.exception("couldn't read the webhooks left by the last run: trying again later")
            self._unread = True
        if left_over := len(self._items):
            log.info("%d webhook(s) from before the restart to deal with", left_over)
        if left_over or self._unread or self._spent:
            self.start()

    def _loop(self) -> None:
        stop = self.svc.stopping
        while not stop.is_set():
            if self._unread and stop.wait(self.RETRY_SECONDS):
                return
            if self._unread:
                self.recover()
            with self.lock:
                for row_id, forget in list(self._spent.items()):
                    self._drop(row_id, forget)
            with self._wake:
                if stop.is_set():
                    return
                item, delay = self._ready()
                if item is None:
                    self._wake.wait(0.5 if delay is None else delay)
                    continue
                if self.svc.jobs.full():  # answered is answered: it waits for its place
                    self._wake.wait(self.FULL_SECONDS)
                    continue
                item.row.pop("retry_at", None)
            if stop.is_set():
                return
            try:
                pause, (status, text) = self._deal(item, background=True)
            except Exception:  # one event never keeps the others
                log.exception("couldn't deal with a webhook of #%s", item.row.get("pr"))
                pause, status, text = 0, 202, "intake failed"
            if pause:
                item.again = True
                item.tried_at = time.monotonic()
                if "retry_at" not in item.row:
                    item.ready_at = item.tried_at + pause
                continue
            self.svc.count_reject(status, text)
            with self._wake:
                self._items.remove(item)

    def _ready(self) -> tuple[Item | None, float | None]:
        """Under _wake: Choose a ready lane head; events without a change number share one FIFO lane."""
        seen = set()
        wall, mono = self.svc.clock(), time.monotonic()
        earliest = best = None
        for item in self._items:
            change = item.row.get("pr") or None
            if change in seen:
                continue
            seen.add(change)
            delay = (item.row["retry_at"] - wall if "retry_at" in item.row else item.ready_at - mono)
            if delay <= 0:
                if best is None or item.tried_at < best.tried_at:
                    best = item
                continue
            earliest = delay if earliest is None else min(earliest, delay)
        return best, None if best else earliest

    def _deal(self, item: Item, background: bool) -> tuple[float, tuple[int, str]]:
        """(seconds until it has to be tried again, or 0 if it is over; what became of it)."""
        svc, local, error = self.svc, self.svc._intake, None
        item.background = background
        local.t, local.item = item.received_ns, item
        answer = 202, "intake failed"
        try:
            answer = svc._act(item.row)
        except Exception as e:
            error = e
        finally:
            local.t = local.item = None
        if item.queued:  # the row is the job's now
            if error:
                log.warning("#%s: its job is queued, but then %s", item.row["pr"], type(error).__name__)
            return 0, answer
        if error is None:
            if answer[0] < 500:
                self._drop(item.id)
                return 0, answer
            if background:  # ferry stops (the next one takes it), or the queue filled up just now
                return self.FULL_SECONDS, answer
            self._drop(item.id, item.row["keys"])
            return 0, answer
        log.warning("intake failed for #%s (%s)", item.row["pr"], type(error).__name__)
        if background and rate_limited(error):
            return self._backoff(item, error), answer
        if background and (item.row.get("expired") or item.row.get("say")):
            status = getattr(cause(error), "status", None)
            if passing(error) or not isinstance(status, int) or not 400 <= status < 500:
                return self.RETRY_SECONDS, answer
            self._drop(item.id)
            return 0, answer
        local.item = item
        try:
            untold = svc._say_failed(item.row, isinstance(error, AccessUnavailable))
        finally:
            local.item = None
        if background and rate_limited(untold):
            return self._backoff(item, untold), answer
        if background and passing(untold):
            return self.RETRY_SECONDS, answer  # nobody can be told either: the code host is away
        self._drop(item.id, item.row["keys"])  # the same event may come again (#195)
        return 0, (202, "refused: access check timed out or unavailable" if isinstance(error, AccessUnavailable)
                   else "intake failed")

    def _backoff(self, item: Item, error: Exception) -> float:
        now = self.svc.clock()
        attempts = item.row.get("limit_attempts", 0)
        delay = retry_delay(error, now, attempts)
        item.row.update(retry_at=now + delay, limit_attempts=attempts + 1)
        try:
            self.svc.state.intake_set(item.id, item.row)
        except Exception:
            log.exception("couldn't save the rate-limit deadline for #%s", item.row["pr"])
        return delay

    def _drop(self, row_id: int, forget: list[str] = ()) -> None:
        if not row_id:
            return
        with self.lock:
            try:
                self.svc.state.intake_drop(row_id, forget)
                self._spent.pop(row_id, None)
                self._mine.discard(row_id)
            except Exception:
                self._spent[row_id] = list(forget)
                log.exception(
                    "couldn't drop a webhook that was dealt with; sending it again will be a duplicate "
                    "until the clean-up succeeds" if forget else
                    "couldn't drop a webhook that was dealt with; retrying cleanup"
                )
                try:
                    # This is no longer an event to run, even after a restart. An empty
                    # list is meaningful: handled events keep their deduplication keys.
                    self.svc.state.intake_set(row_id, {"drop_forget": self._spent[row_id]})
                except Exception:
                    log.exception("couldn't save the webhook cleanup for restart")
                self.start()

    def spend(self, job) -> None:
        """A job that ended without a row of its own: its event is dealt with."""
        row_id, job.intake = job.intake, 0
        self._drop(row_id)

    def said(self, text: str) -> bool:
        """Save what the event at hand is told, before it is posted. True if an earlier try got it out already."""
        item = getattr(self.svc._intake, "item", None)
        if item is None:
            return False
        if item.row.get("say") != text:
            self.svc.state.intake_set(item.id, {**item.row, "say": text})
            item.row["say"] = text
        return item.again and self.svc._is_on(item.row["pr"], text, item.row["at"])
