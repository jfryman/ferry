"""ferry as a service: a GitHub App webhook receiver driving the engine (Atlantis-style).

  GitHub ──webhook──▶ Service.handle()  verify signature, dedupe, decide, enqueue (fast)
                              │
                         one worker thread (jobs run one at a time)
                              │
          Workspace: default branch (ferry.yaml) + PR at the exact head SHA (playbooks)
          job_credentials: OpenBao token, throwaway SSH key + CA certificate, vault password
          Engine.plan / Engine.apply / Engine.drift  ──▶ comments on the PR as the App

Events:
  pull_request opened/reopened/synchronize/ready_for_review  plan, if the author may (plan rule)
  pull_request closed                                        release the PR's locks
  issue_comment "/ferry plan [inventory] [--sha C] [--limit P]"  plan, if the commenter may (#102: P narrows it)
  issue_comment "/ferry apply [inventory] [--sha C]"          apply (the engine checks every gate)

Comment commands are pinned to the head the commenter saw: `--sha` names it; without it, ferry
uses the PR head as of the comment's created_at, which it knows from the signed pull_request events
(state.head_since). A head that arrived after the comment, or one ferry hasn't seen arrive, is
refused with a note; so is a job whose PR moved before the worker got to it. For someone else's PR
the comment vouches for code the commenter read; this is what makes that vouching hold.

Replays: X-GitHub-Delivery isn't covered by the signature, so a captured body could be resent under
a new delivery id. ferry remembers both the delivery id and a digest of the signed body in its state
file (state.SQLiteState, so it survives restarts), and refuses events whose own timestamps (the
comment's created_at/updated_at, the PR's updated_at) are older than max_event_age_minutes.

Plan rule: a plan runs the PR's playbooks (check mode, but check_mode: false tasks, lookups and
plugins run for real) with root SSH access, so ferry plans automatically only for authors with write
access; anyone else's PR waits for a `/ferry plan` comment from someone with write access.
ferry.yaml comes from the default branch, so a PR can't change these rules.

GitLab: gitlab_service.GitLabService is the same service with GitLab's webhook intake; everything
after the decision (the queue, the worker, the engine) is shared.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import json
import logging
import os
import queue
import signal
import socket
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from . import config as config_mod
from . import extra_vars as variables, limits as limits_mod, render, tracing, why as why_mod
from .credentials import OpenBao, job_credentials
from .s3state import Away, Fenced
from .inventory_blocks import InventoryBlocks
from .ssh import known_hosts, host_key_env
from .engine import Engine, Outcome, matched_no_hosts, nothing_to_apply, unchanged
from .locks import LockStore, Lock
from .runner import AnsibleRunner, RunNotStarted
from .sanitize import Redactor
from . import __version__
from .metrics import RESULTS, Metrics, reject_reason
from .results import RunResult
from .state import MemoryState
from .vcs.base import Note, is_not_found
from .vcs.github import GitHubBackend
from .webhook import classify_command, command_groups, command_options
from .galaxy import collections_path as galaxy_path
from .why import Why, because
from .workspace import CheckoutError, Workspace

log = logging.getLogger("ferry.service")

PLAN_ACTIONS = {"opened", "reopened", "synchronize", "ready_for_review"}
WAITING_MARKER = "<!-- ferry:waiting"
CLOSED = "closed"  # the `reason` in the row of an unlock that a close or merge asked for (#196)


def verify_signature(secret: bytes, body: bytes, header: str | None) -> bool:
    """X-Hub-Signature-256: 'sha256=' + HMAC-SHA256(secret, body), compared in constant time."""
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def parse_time(value) -> float | None:
    """A code host timestamp as epoch seconds: GitHub's '2026-01-02T03:04:05Z', GitLab's
    '2026-01-02 03:04:05 UTC' or ISO 8601 with an offset. None if missing or unreadable."""
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    s = re.sub(r"\s*(UTC|Z)$", "+00:00", s)
    s = re.sub(r"\s+([+-]\d{2}):?(\d{2})$", r"\1:\2", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def delivery_keys(delivery: str, body: bytes) -> list[str]:
    """What makes a delivery a duplicate: its id, or the exact signed body under any id."""
    return ([f"id:{delivery}"] if delivery else []) + ["body:" + hashlib.sha256(body).hexdigest()]


COMMANDS = ("plan", "apply")
SCHEDULED = ("drift", "catchup")  # jobs the service starts on its own


def parse_allow_commands(value: str | None) -> tuple:
    """FERRY_ALLOW_COMMANDS: comma-separated commands; unset means all of them."""
    if value is None:
        return COMMANDS
    items = [x.strip().lower() for x in value.split(",") if x.strip()]
    bad = [x for x in items if x not in COMMANDS]
    if bad:
        raise ValueError(f"FERRY_ALLOW_COMMANDS: unknown command(s) {bad}; known: {list(COMMANDS)}")
    return tuple(dict.fromkeys(items))


def _valid_id(value) -> bool:
    """A code host object id: a positive int (JSON true is not one)."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


AUTO_PASS = "no changes, nothing to apply (auto)"  # apply.auto_pass_unchanged
UNSAVED = "was applied, but ferry couldn't save all of it"  # why the next inventory doesn't run (#194)


def job_result(result: dict) -> str:
    """One of metrics.RESULTS: ok; skipped (the PR moved on); refused (a gate said no, nothing ran);
    failed (ansible ran and wasn't clean); error (ferry couldn't finish)."""
    if result.get("skipped") is True:
        return "skipped"
    if result.get("error") or any(o.get("unsaved") for o in (result.get("inventories") or {}).values()):
        return "error"
    if result.get("ok"):
        return "ok"
    # An inventory of named playbooks sums up their reasons, "not run after earlier failure" too, so only
    # each playbook by itself says whether a gate or Ansible stopped it (#250).
    outcomes = [o for inv in (result.get("inventories") or {}).values()
                for o in ((inv.get("playbooks") or {}).values() or [inv])]
    if not outcomes:  # refused before ferry looked at any inventory
        return "refused" if result.get("reasons") else "failed"
    return "refused" if all(o["ok"] or (o.get("reasons") and not o.get("ran")) for o in outcomes) else "failed"


class _NoRunner:
    """For the credential-free apply pre-check: it must never run anything."""

    def run(self, req):
        raise RuntimeError("the apply pre-check must not run ansible")


class HeadMoved(Exception):
    """A pinned job's PR head isn't the commit the comment was about any more."""


class NotOpen(Exception):
    """The PR was closed or merged before the job ran."""


class NotSaved(Exception):
    """The state file doesn't say that the job runs, so it doesn't run (#197)."""

    cause = "state_not_saved"


class OldRun(Exception):
    """A plan or apply that ferry started before its restart may still be going on the hosts (#196)."""

    cause = "earlier_run"


class NotHandled(Exception):
    """The PR targets a base branch ferry doesn't handle."""


@dataclass
class Job:
    action: str  # plan | apply | unlock | drift | catchup
    pr: int = 0
    sha: str = ""
    user: str = ""
    inventory: str | None = None
    delivery: str = ""
    pinned: bool = False  # from a comment: run exactly `sha`, and say so on the PR if it moved
    comment_id: int = 0  # the comment that asked for it, if any (ferry reacts to it, #89)
    limit: str | None = None  # `/ferry plan --limit PATTERN` (#102), checked by limits.problem()
    base: str = ""  # automatic plans: the change's base branch, as the webhook said
    # The ack (#89): the comment posted when the job was queued, edited as it runs and replaced by its
    # first result. `id` is the job's row in the state file, `seq` its place in the queue.
    id: int = 0
    seq: int = 0
    ack: int = 0
    ack_used: bool = False  # the ack now holds a result
    posted: bool = False  # a result went to a new comment
    answered: bool = False  # a result is out, wherever it went: too late to share this plan (#136)
    shares: list = field(default_factory=list)  # people's requests this plan was said to cover (#136)
    share_url: str = ""  # a retry can itself share another plan
    tags: str | None = None
    skip_tags: str | None = None
    extra_vars: dict | None = None
    extra_vars_names: list | None = None
    playbook: str | None = None  # `/ferry plan --playbook PATH`; None is ferry.yaml's default
    # For the job's trace (#134), in epoch ns: when its webhook arrived and when it was queued.
    received_ns: int = 0
    queued_ns: int = 0
    # #156: (inventory, url, LiveRun) of each run this job started, and the first host that failed.
    live: list = field(default_factory=list)
    live_failed: str = ""
    page: object = None  # #198: the job's own page (job_page.JobPage), linked from its first comment on
    queued_at: float = 0
    running_at: float | None = None
    saved: bool = False  # its row says "running": no plan or apply goes on without (#197)
    opened: float = 0  # its row's `started`: with the number, what its page is known by after a restart (#198)
    restored: bool = False  # an unlock after a close, kept over a restart (#196)
    still_open: bool | None = None  # and the change's state, read just before


class _JobVCS:
    """The code host as a running job's engine sees it: the job's first comment replaces its ack."""

    def __init__(self, svc: "Service", job: Job):
        self._svc, self._job = svc, job

    def __getattr__(self, name):
        return getattr(self._svc.vcs, name)

    def post_note(self, cr_id: int, body: str):
        marker = render.trusted_marker(body, self._svc.marker_key())
        if marker and marker[0] == "apply_start":
            # Attempt records must survive ack/error/restart edits, so never put one in an ack.
            note = self._svc.vcs.post_note(cr_id, body)
            # A final result must be newer than its start record, never an edit of an older ack.
            self._svc._fence[cr_id] = self._svc._seq
            return note
        return self._svc._post_result(self._job, cr_id, body)


class JobLive:
    """#156: what the engine starts a run's live page through. Gives the run its id before it starts
    and edits the job's ack to link it ("running ... Live: <url>"), and once more on the first failure."""

    def __init__(self, svc: "Service", job: "Job | None"):
        self._svc, self._job = svc, job

    def begin(self, *, action: str, change, inventory: str, sha: str, user: str, scope: str, expect, red,
              busy_marker: str, classes, plan_run: str | None = None, catchup_of: str | None = None):
        from . import audit as audit_mod
        svc = self._svc
        hub = svc.live
        if hub is None or svc.audit is None:
            return None
        rid = audit_mod.new_run_id(svc.clock())
        expected = None
        if plan_run:  # an apply runs the approved plan's tasks: its count is the total
            row = svc.audit.store.live_get(plan_run)
            if row and isinstance(row["meta"].get("tasks"), int):
                expected = row["meta"]["tasks"]
        run = hub.start(rid, red=red, busy_marker=busy_marker, classes=classes, expect=expect,
                        meta={"action": action, "repo": svc.audit.repo, "change": change or None,
                              "inventory": inventory, "sha": sha, "user": user, "scope": scope,
                              "expected_tasks": expected, "catchup_of": catchup_of})
        job = self._job
        if job is None or not job.pr or change != job.pr:
            return run
        svc._page(job, "run", inventory, rid)
        if job.ack and not job.ack_used:
            job.live.append((inventory, svc.audit.url(rid), run))
            svc._edit_ack(job, svc._ack_body(job, "running", svc._live_note(job)))
        else:
            # The ack already holds an earlier inventory's result (several inventories in one job):
            # this run gets a "running" comment of its own, which its result then replaces.
            job.live, job.live_failed = [(inventory, svc.audit.url(rid), run)], ""
            svc._confirm_pages()
            try:
                note = svc.vcs.post_note(job.pr, svc._ack_body(job, "running", svc._live_note(job)))
            except Exception as e:  # noqa: BLE001 - a comment never stops a run
                log.warning("couldn't post the live link on #%s (%s)", job.pr, type(e).__name__)
                return run
            job.ack, job.ack_used = note.id, False
            if job.id:
                try:
                    svc.state.update_job(job.id, {"ack": job.ack})  # a restart then says it stopped
                except Exception:  # noqa: BLE001
                    log.exception("couldn't store the ack of job %s", job.id)
        run.on_first_failure = lambda r, host: self._failed(r, host)
        return run

    def _failed(self, run, host: str) -> None:
        job, svc = self._job, self._svc
        if job is None or not job.ack or job.ack_used:
            return
        job.live_failed = host
        svc._edit_ack(job, svc._ack_body(job, "running", svc._live_note(job)))


@dataclass
class Settings:
    repo: str  # OWNER/NAME (GitLab: path_with_namespace) this service is for
    mode: str = "webhook"  # explicit opt-in; run-only never mounts webhook intake
    project_id: str | None = None  # GitLab: the numeric project id, also accepted in webhooks
    default_branch: str = "main"
    ssh_user: str | None = None
    drift_interval_hours: float = 0.0  # 0: no scheduled drift runs
    drift_write_report: bool = True
    # #154: hosts an apply skipped because a guard deferred them are caught up from the default branch
    # once the change merges: re-checked at their ETA, else every catchup_interval_minutes (0: never
    # re-checked; they stay pending and count as overdue). Pending longer than catchup_overdue_hours:
    # ferry_deferred_hosts_overdue.
    catchup_interval_minutes: float = 15.0
    catchup_overdue_hours: float = 24.0
    max_queued_jobs: int = 50  # beyond this, webhooks get 503 (the code host retries or the user re-comments)
    job_timeout_minutes: float = 0.0  # 0: no limit. Keep it below the SSH certificate's TTL.
    # Events whose own timestamps are older than this are refused (replays, very late redeliveries).
    max_event_age_minutes: float = 10.0
    max_clock_skew_seconds: float = 300.0  # how far in the future an event's timestamp may be
    # HTTP: webhook bodies are small; cap them, and drop connections that stall.
    max_body_bytes: int = 1024 * 1024
    request_timeout_seconds: float = 15.0
    max_connections: int = 32
    # ansible-galaxy on the change's requirements.yml (#26): "install" or "skip" (images that ship
    # their collections; requirements.yml is then never read). Runs in the executor when there is one.
    galaxy: str = "install"
    galaxy_server: str | None = None  # pin the Galaxy server; requirements naming other sources fail
    galaxy_timeout_seconds: float = 300.0
    collections_max_age_days: float = 14.0
    executor_socket: str | None = None
    # Switches (#28), set by the operator, never by a repo: which comment commands this ferry takes
    # (FERRY_ALLOW_COMMANDS), automatic plans off (FERRY_DISABLE_AUTOPLAN), and a directory whose
    # `disable-apply` / `disable-autoplan` files switch those off while the service runs.
    # Post `ferry/plan: <inv>` and `ferry/apply: <inv>` commit statuses (#29); needs "Commit
    # statuses: write" on the GitHub App (Developer on GitLab). Off by default.
    commit_status: bool = False
    allow_commands: tuple = ("plan", "apply")
    disable_autoplan: bool = False
    switch_dir: str | None = None
    run_oidc_issuer: str | None = None
    run_oidc_audience: str | None = None
    run_allowed_subjects: tuple = ()
    run_allowed_groups: tuple = ()
    run_name_claim: str = "name"
    run_lease_seconds: float = 300.0
    run_cert_ttl: str = "15m"  # CLI certificates only; the role's max_ttl still caps it
    run_ssh_role: str | None = None       # CLI certificates' signing role; None: the service's role
    run_ssh_principal: str | None = None  # CLI certificates' principal; None: the service's
    # Audit pages (#152): every plan/apply stored in an append-only SQLite file and served at
    # <audit_url>/runs/<id>. Off unless audit_db is set; audit_url is then required (the comment's link).
    audit_db: str | None = None
    audit_url: str | None = None
    audit_port: int = 0  # 0: on the main listener; else only on this port (put the auth proxy in front of it)
    audit_auth: str = "header"  # header: trust a forward-auth proxy's user header; off: no check
    audit_user_header: str = "x-authentik-username"
    audit_groups_header: str = "x-authentik-groups"
    audit_groups: tuple = ()  # with header auth: the groups header must name one of these
    # #156: the live run view's caps (streams held open by browsers; they don't use max_connections).
    live_max_per_run: int = 100
    live_max_viewers: int = 400


@dataclass
class Service:
    # How the waiting note names things; the GitLab service says MR / Developer access.
    noun = "PR"
    access = "write access"

    settings: Settings
    vcs: GitHubBackend | None
    locks: LockStore
    workspace: Workspace
    secret: bytes
    startup_secret_values: tuple[str, ...] = field(default=(), repr=False, kw_only=True)
    bao: OpenBao | None = None
    state: MemoryState = field(default_factory=MemoryState)  # seen deliveries; SQLiteState in serve
    metrics: Metrics = field(default_factory=Metrics)
    runner_factory: Callable[[Path, str, dict], object] = field(
        default=lambda repo, marker, env: AnsibleRunner(repo, marker, env=env))
    clock: Callable[[], float] = time.time

    def __post_init__(self):
        self.jobs: "queue.Queue[Job | None]" = queue.Queue(maxsize=self.settings.max_queued_jobs)
        self.last_job: dict = {}
        self._job_red: Redactor | None = None  # the running job's redactor, for its error report
        self.inventory_blocks = InventoryBlocks(self)
        self._drift_recovery_pending = True
        self._drift_recovery_mutex = threading.Lock()
        self.runs = None
        if self.settings.run_oidc_issuer and self.settings.run_oidc_audience:
            from .runs import Runs
            if self.settings.run_lease_seconds <= 0:
                raise ValueError('run lease must be positive')
            from .runs import duration_seconds
            duration_seconds(self.settings.run_cert_ttl)  # fail at startup, not on the first run
            self.runs = Runs(self)
        self._status_off = False  # the code host refused a status for lack of permission: stop trying
        self._running: dict[tuple, str] = {}  # statuses this job set to running: (sha, kind, inv) -> kind
        self._settled: set[tuple[str, str, str]] = set()  # statuses that this job has ended
        self._current: Job | None = None  # the job whose statuses _status posts: they link its page (#198)
        # Acks (#89): posted and queued under one mutex, so the acks on a PR are in queue order and an
        # edited result sits where a new comment would have. A result that has to go to a new
        # comment (an edit failed, a second inventory) is newer than the acks of every job queued
        # before it: `_fence[pr]` is the last such seq, and those jobs post new comments too. That
        # keeps "the newest plan or unlock comment" the one that ran last.
        self._enqueue_mutex = threading.Lock()
        self._intake = threading.local()  # when the delivery being handled arrived (tracing, #134)
        self._pending: dict[int, Job] = {}  # queued or running, protected by _enqueue_mutex
        self.standby = getattr(self.state, "deferred", False)
        self.stopping = threading.Event()  # SIGTERM (#175): the running job ends, nothing else starts
        self._active: Job | None = None  # what the worker runs, protected by _enqueue_mutex
        # #194: rows of the last run that aren't closed yet (None: any of them), and when to try again.
        self._status_recovery = threading.local()
        self._status_mutex = threading.RLock()
        self._unread: set[int] | None = set()
        self._reread_at = 0.0
        self._retire_at = 0.0
        self._pages_left = False  # #198: pages of the last run that couldn't be closed yet
        self._unclosed: dict[int, dict] = {}  # rows of this run's own jobs that ended, but couldn't be saved
        self._reclose_at = 0.0
        self._left: list[Job] = []  # unlocks the last run didn't get to (#196), and when to try them (again)
        self._left_at = 0.0
        self._left_unread = False  # their rows couldn't be read yet
        self._left_waits = False  # the log says that they wait for an old run
        self._seq = 0
        self._fence: dict[int, int] = {}
        self._inventories: tuple = ()  # from the last ferry.yaml a job loaded: for "queued" statuses
        self._bases: frozenset = frozenset({self.settings.default_branch})  # and the bases it handles
        self._catchup_queued: set[str] = set()  # inventories with a catch-up job queued or running (#154, #159)
        self._catchup_mutex = threading.Lock()
        self.audit = None  # audit.AuditSink (#152)
        self.audit_auth = None
        self.live = None  # live.LiveHub (#156), with the audit pages
        if not self.standby:
            self.setup_audit()

    def open_stores(self):
        """Called only after claim, before recovery or any database-backed request."""
        if getattr(self.state, "deferred", False):
            self.state.initialize()
            self.locks.initialize()
            if self.runs is not None:
                self.runs.initialize()
            self.setup_audit()

    def setup_audit(self) -> None:
        """#152: the audit store and access rule, from the settings (off without audit_db)."""
        persistence = getattr(self.state, "persistence", None)
        if persistence or self.settings.audit_db:
            from . import audit as audit_mod
            if not persistence and not self.settings.audit_url:
                raise ValueError("FERRY_AUDIT_DB needs FERRY_AUDIT_URL (the base URL the comment links to)")
            self.audit_auth = audit_mod.parse_auth(self.settings.audit_auth, self.settings.audit_user_header,
                                                   self.settings.audit_groups_header, ",".join(self.settings.audit_groups))
            if persistence:
                from .s3audit import S3Audit
                store = S3Audit(persistence.remote, persistence.persist, self.clock,
                                persist_later=persistence.persist_later).bind(
                                    database=persistence.path, key=self.audit_key())
                store.permanence(self.metrics)
                persistence.audit_store = store
                persistence.persist()
            else:
                store = audit_mod.AuditStore(self.settings.audit_db, key=self.audit_key())
            try:
                self.audit = audit_mod.AuditSink(store, self.settings.audit_url, self.settings.repo,
                                                 allow_empty=bool(persistence))
            except BaseException:
                store.close()
                raise
        if self.audit is not None and self.settings.audit_url and getattr(self, "live", None) is None:
            from .live import LiveHub
            self.live = LiveHub(self.audit.store, clock=self.clock, per_run=self.settings.live_max_per_run,
                                total=self.settings.live_max_viewers)

    def recover_drift(self):
        """One recovery per service lifetime, never reap this process's own live drift.

        Shared SQLite has one service owner. Only the configured serial sidecar can
        certify no previous execution remains. With no sidecar, fail closed: an orphan
        local process cannot safely be inferred dead from a new service PID.
        """
        persistence = getattr(self.state, "persistence", None)
        if persistence:
            # A sidecar on this node cannot certify that a former node is idle. What a former owner had
            # started became a block at the takeover (InventoryBlocks._take_over), so no lock has to wait.
            if not persistence.ready():
                return
            self._drift_recovery_pending = False
            return
        with self._intake_lock(self._drift_recovery_mutex):
            if not self._drift_recovery_pending or not self.state.claim():
                return  # done, or another ferry still works on this state file: its drift may be running
            if not self.settings.executor_socket:
                return
            from .executor import idle_barrier
            if idle_barrier(self.settings.executor_socket):
                self.locks.release_all('drift')
                self._drift_recovery_pending = False

    def _old_runs_over(self) -> bool:
        """Whether no run that a former ferry started can still be going: the executor was idle once since this
        ferry works. Without an executor nobody can tell, as with a drift lock."""
        if self._drift_recovery_pending:
            try:
                self.recover_drift()
            except Exception:
                log.exception("couldn't free the drift lock of the last run")
        return not self._drift_recovery_pending

    def marker_key(self) -> bytes:
        """Signs ferry's plan/apply markers: derived from the webhook secret, which only the service
        (and the code host) holds, never a PR or a playbook."""
        return hmac.new(self.secret, b"ferry plan marker v1", hashlib.sha256).digest()

    def audit_key(self) -> bytes:
        """Seals audit records (#152): derived from the webhook secret, like the marker key."""
        return hmac.new(self.secret, b"ferry audit seal v1", hashlib.sha256).digest()

    # ---- webhook (fast path: decide and enqueue) ------------------------------------------------

    def readiness(self) -> tuple[int, str]:
        """One nonsecret admission decision for load balancers and webhook intake."""
        persistence = getattr(self.state, "persistence", None)
        if self.stopping.is_set():
            if persistence:
                persistence.request_scan()
            return 503, STOPPING
        if self.standby or (persistence and not persistence.accepting()):
            if persistence:
                persistence.request_scan()
            return 503, STANDBY
        return 200, "ready"

    def receive(self, headers, body: bytes, respond=None) -> tuple[int, str]:
        persistence = getattr(self.state, "persistence", None)
        if persistence:
            with persistence.intake():
                return self._receive(headers, body, respond)
        return self._receive(headers, body, respond)

    def _receive(self, headers, body: bytes, respond=None) -> tuple[int, str]:
        """The HTTP entry point: handle the delivery, and count it if it was refused."""
        # S3 acknowledgements must wait for the durable job/intake path. In
        # particular GitLab's local-mode access-check early reply is not durable.
        self._intake.respond = None if getattr(self.state, "persistence", None) else respond
        self._intake.t = tracing.now_ns()  # the job's trace starts here (#134)
        try:
            # Before the dedupe: a redelivery to the ferry that comes next must count.
            status, text = self.readiness()
            if status == 200:
                try:
                    status, text = self.handle_request(headers, body)
                except (Away, Fenced):
                    status, text = 503, STANDBY
        finally:
            self._intake.respond = None
            self._intake.t = None
        if status == 503:
            persistence = getattr(self.state, "persistence", None)
            if persistence:
                persistence.request_scan()
        self.count_reject(status, text)
        return status, text

    def count_reject(self, status: int, text: str) -> None:
        reason = reject_reason(status, text)
        if reason:
            self.metrics.inc("ferry_webhook_rejected_total", reason=reason)

    # ---- switches (#28) ------------------------------------------------------------------------

    def _switch(self, name: str) -> tuple[bool, str]:
        """(on, reason) for the operator's switch file `name` in switch_dir. Read on every request,
        so `touch` and `rm` take effect at once. A directory ferry can't check counts as on."""
        d = self.settings.switch_dir
        if not d:
            return False, ""
        path = os.path.join(d, name)
        try:
            if not os.path.lexists(path):
                return False, ""
        except OSError:
            return True, f"can't check {path}"
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                note = fh.readline(201).strip()
        except OSError:
            note = ""
        return True, note or f"{path} exists"

    def switches(self, *, fresh=False) -> dict:
        """What this ferry does right now: {"plan", "apply", "autoplan": bool, "why": {off: reason}}."""
        from .s3store import StoreError
        st, why = self.settings, {}
        on = {c: c in st.allow_commands for c in COMMANDS}
        for c in COMMANDS:
            if not on[c]:
                why[c] = "FERRY_ALLOW_COMMANDS"
        frozen, reason = self._switch("disable-apply")
        if on["apply"] and frozen:
            on["apply"], why["apply"] = False, reason
        auto = on["plan"]
        if not on["plan"]:
            why["autoplan"] = "plan is disabled"
        elif st.disable_autoplan:
            auto, why["autoplan"] = False, "FERRY_DISABLE_AUTOPLAN"
        else:
            off, reason = self._switch("disable-autoplan")
            if off:
                auto, why["autoplan"] = False, reason
        persistence = getattr(self.state, "persistence", None)
        if persistence:
            try:
                shared = persistence.refresh_switches() if fresh else persistence.switch_values
                if shared is None:
                    raise ValueError
                if not shared['apply']['on']:
                    on['apply'], why['apply'] = False, shared['apply']['reason'] or 'operator switch'
                if not shared['autoplan']['on']:
                    auto, why['autoplan'] = False, shared['autoplan']['reason'] or 'operator switch'
            except (StoreError, ValueError):
                on['apply'], why['apply'] = False, 'S3 operator switches unreadable'
                auto, why['autoplan'] = False, 'S3 operator switches unreadable'
        return {"apply": on["apply"], "autoplan": auto, "plan": on["plan"], "why": why}

    def halted(self) -> str | None:
        """Why nothing new starts here whatever S3 says, asked again after a request to it that may have hung."""
        if self.stopping.is_set():
            return "ferry is stopping"
        return "this copy of ferry is a standby" if self.standby else None

    def _disabled(self, action: str, *, fresh=False) -> str | None:
        """Why `action` won't run on this ferry now, as the note says it; None if it may."""
        sw = self.switches(fresh=fresh)
        if action in COMMANDS and not sw[action]:
            why = sw["why"].get(action, "")
            if why.startswith(("FERRY_", "/", "can't check")) or why.endswith(" exists"):
                why = "the operator switched them off"  # paths and variable names stay in the log
            from .render import inline
            return Why("switched_off",
                       f"{ {'apply': 'applies', 'plan': 'plans'}[action]} are disabled on this ferry: {inline(why)}")
        return None

    # ---- commit statuses (#29) ----------------------------------------------------------------

    def _status(self, sha: str, kind: str, inv: str, state: str, description: str) -> None:
        """Best effort: a status that can't be posted never fails the job."""
        if not self.settings.commit_status or self._status_off or not sha:
            return
        key = (sha, kind, inv)
        if state == "running":
            if key in self._running:  # already says so
                return
            self._running[key] = kind
        else:
            self._running.pop(key, None)
            self._settled.add(key)
        self._post_status(sha, kind, inv, state, description, self._current)

    def _post_status(self, sha: str, kind: str, inv: str, state: str, description: str,
                     job: Job | None = None) -> None:
        # Queue insertion and recovery may already hold _enqueue_mutex. This
        # separate lock serializes every generation check/save and publication.
        with self._intake_lock(self._status_mutex):
            self._write_status(sha, kind, inv, state, description, job)

    def _write_status(self, sha, kind, inv, state, description, job):
        persistence = getattr(self.state, "persistence", None)
        if persistence and persistence.failure:
            return
        if not self.settings.commit_status or self._status_off or not sha:
            return
        try:
            if job is not None and job.id:
                claims = self.state.safety_rows("status_claim")
                key = f"{job.pr}:{sha}:{kind}:{inv}"
                previous = next((claim for claim in claims if claim.get("key") == key), None)
                # "queued" is written by the intake and can come late. Everything after it comes from the one
                # worker, in order: a job with several projects goes back to running after each of them.
                phase = 0 if description == "queued" else 1
                if previous and (previous["job"] > job.id or
                                 (previous["job"] == job.id and previous.get("phase", -1) > phase)):
                    return
                self.state.safety_put("status_claim", key,
                    dict(key=key, job=job.id, pr=job.pr, sha=sha, action=kind, inventory=inv,
                         phase=phase, state=state, description=description))
        except Exception:
            if getattr(self._status_recovery, "strict", False):
                raise
            log.warning("commit status not sent: its ownership claim could not be saved")
            return
        self._confirm_pages()
        try:
            with tracing.span("ferry.status", {"ferry.status.kind": kind, "ferry.inventory": inv,
                                               "ferry.status.state": state}):
                self.vcs.set_status(sha, f"ferry/{kind}: {inv}", state, description,
                                    self._status_link(job, inv, state))
        except Exception as e:
            code = getattr(e, "status", None)
            if code in (401, 403, 404):
                self._status_off = True
                log.warning("can't post commit statuses (HTTP %s): the GitHub App needs \"Commit statuses: "
                            "write\" (Developer on GitLab); not trying again until restart", code)
            else:
                log.warning("couldn't post commit status ferry/%s: %s (%s)", kind, inv, type(e).__name__)
            if (getattr(self._status_recovery, "strict", False)
                    and not (isinstance(code, int) and 400 <= code < 500 and code not in (408, 429))):
                raise

    def _plan_status(self, sha: str, inv: str, out, rules=None, pr: int = 0) -> None:
        extra = (out.extra or {}).get("playbook")
        if out.ok and extra:  # says nothing about the default playbook: `ferry/apply` never passes on it
            self._status(sha, "plan", inv, "success", f"plan of {extra} is clean"[:140])
            self._status(sha, "apply", inv, "pending", f"only {extra} planned; the default playbook isn't"[:140])
        elif out.ok and out.extra.get("noop"):
            self._status(sha, "plan", inv, "success", "no host is affected")
            self._status(sha, "apply", inv, "success", "nothing to apply")
        elif out.ok and matched_no_hosts(out.extra or {}):  # #117: an empty inventory blocks nothing
            self._status(sha, "plan", inv, "success", "no host matched")
            self._status(sha, "apply", inv, "success", "nothing to apply")
        elif out.ok:
            self._status(sha, "plan", inv, "success", "plan is clean")
            if (rules is not None and rules.auto_pass_unchanged and unchanged(out.extra or {})
                    and self._still_head(pr, sha)):
                # apply.auto_pass_unchanged: check mode changed nothing on any host it reached
                self._status(sha, "apply", inv, "success", AUTO_PASS)
            else:
                self._status(sha, "apply", inv, "pending", "planned; not applied yet")
        else:
            self._status(sha, "plan", inv, "failure", "plan is not clean" if out.run is not None else "plan refused")

    def _still_head(self, pr: int, sha: str) -> bool:
        """Whether sha is still the change's head (a plan of an older head is never auto-passed).
        Unreadable: False."""
        try:
            return bool(pr) and self.vcs.get_change_request(pr).head_sha == sha
        except Exception as e:
            log.info("couldn't read #%s's head (%s); not auto-passing", pr, type(e).__name__)
            return False

    def _auto_rebase(self, cfg, cr, job: Job) -> dict | None:
        """apply.auto_rebase: a change behind its base is rebased by the code host (GitLab's rebase:
        no force-push, so nothing ferry hasn't seen is overwritten) instead of planned or refused there.
        The rebase's push event plans the new head. None: not rebased (up to date, unknown, a conflict,
        no permission, a backend without rebase); the usual path then warns (plan) or refuses (apply)."""
        rebase = getattr(self.vcs, "rebase", None)
        if not cfg.apply.auto_rebase or rebase is None or cr.draft or cr.has_conflicts:
            return None
        try:
            behind = self.vcs.behind_by(cr)
        except Exception:
            return None  # the engine says it couldn't tell, and refuses the apply
        if not isinstance(behind, int) or behind <= 0:
            return None
        try:
            new = rebase(cr)
        except Exception as e:
            log.info("#%s: rebase onto %s not done (%s: %s)", cr.id, cr.target_branch, type(e).__name__, e)
            return None
        for (sha, kind, inv) in list(self._running):
            self._status(sha, kind, inv, "canceled", f"rebased onto {cr.target_branch}"[:140])
        auto = self.switches()["autoplan"]
        then = ("ferry plans the new head now (automatic playbooks only; request manual playbooks again)" if auto else
                "automatic plans are off: comment `/ferry plan` to plan the new head")
        if job.action == "apply":
            then += ("; your `/ferry apply` didn't run: apply again once the new plan is in "
                     "(an approval of the same diff still counts where `apply.keep_approval_on_same_diff` is on)")
        why = (
            f"This {self.noun} was {behind} commit(s) behind `{cr.target_branch}`, so ferry rebased it with "
            f"the code host's own rebase (no force-push) instead of {'refusing the apply' if job.action == 'apply' else 'planning a stale branch'}: "
            f"`{cr.head_sha[:12]}` → `{new[:12]}`. {then[0].upper() + then[1:]}.")
        self._page_reason(job, why)
        self._post_result(job, job.pr, f"### ferry: rebased onto `{cr.target_branch}`\n\n{why}")
        self.metrics.inc("ferry_rebases_total")
        why = Why("rebased", f"rebased onto `{cr.target_branch}` (now `{new[:12]}`); apply again once it is planned")
        if job.action == "apply":
            return {"ok": False, "rebased": new[:12], "inventories": {"*": {"ok": False, "reasons": [why]}}}
        return {"ok": False, "skipped": True, "rebased": new[:12], "error": why}

    def _apply_status(self, sha: str, inv: str, out, user: str, *, pr: int | None = None,
                      engine: Engine | None = None) -> None:
        if engine is not None and engine.cfg.playbooks and pr is not None:
            self._project_apply_status(engine, pr, sha, inv)
            return
        extra = (out.extra or {}).get("playbook")
        if out.ok and extra:
            # `ferry/apply` can gate the merge, and it means the default playbook. Fail it, not pending:
            # GitLab refuses running -> pending (#117).
            self._status(sha, "apply", inv, "failure", f"only {extra} applied; plan the default playbook next"[:140])
        elif out.ok:
            self._status(sha, "apply", inv, "success", f"applied by {user}"[:140] if user else "applied")
        elif out.run is not None and out.extra.get("ok") and out.extra.get("unsaved") is not None:
            self._status(sha, "apply", inv, "failure", "applied, but not all of it was saved: see the comment")
        elif out.run is not None:
            blocked = self.inventory_blocks.refusal(inv)
            description = ("job limit reached; inventory blocked; tasks may still run on hosts" if out.run.timed_out else
                           "no proof Ansible ended; inventory blocked; tasks may still run on hosts") if blocked else "apply had failures"
            self._status(sha, "apply", inv, "failure", description)
        else:
            self._refused_status(sha, inv, out.reasons)

    def _project_apply_status(self, engine: Engine, pr: int, sha: str, inv: str, files=None) -> bool:
        """A named result never supplies an inventory status by itself, including after restart."""
        complete, missing = engine.project_gate(pr, sha, inv, files=files)
        description = "all affected playbooks applied or unchanged" if complete else "not applied: " + ", ".join(missing)
        self._status(sha, "apply", inv, "success" if complete else "failure", description[:140])
        return complete

    def _refused_status(self, sha: str, inv: str, reasons: list[str]) -> None:
        """A refused apply ends its status, with the comment's reason (#117). Never back to pending:
        GitLab refuses running -> pending, and a status left running holds the MR's pipeline."""
        self._status(sha, "apply", inv, "failure", f"refused: {reasons[0]}" if reasons else "refused")

    def render_metrics(self) -> str:
        try:
            sw = self.switches()
            for k in ("plan", "apply", "autoplan"):
                self.metrics.set("ferry_enabled", 1.0 if sw[k] else 0.0, switch=k)
        except Exception:  # never fail the endpoint
            log.exception("couldn't read the switches")
        count = getattr(self.locks, "count", None)
        live = {"ferry_queue_depth": self.jobs.qsize}
        if count is not None:
            live["ferry_locks_held"] = count
        live["ferry_deferred_hosts_pending"] = lambda: float(len(self.state.defer_rows()))
        live["ferry_deferred_hosts_overdue"] = lambda: float(len(self.overdue_hosts()))
        live["ferry_standby"] = lambda: float(self.standby)
        persistence = getattr(self.state, "persistence", None)
        if persistence:
            live["ferry_s3_unavailable"] = lambda: float(not persistence.accepting())
            live["ferry_standby"] = lambda: float(self.standby or not persistence.accepting())
        live["ferry_inventory_blocks"] = lambda: float(len({r["inventory"] for r in self.state.blocks()}))
        if self.standby:
            live = {"ferry_standby": lambda: 1.0}
        return self.metrics.render(live, version=__version__)

    def handle_request(self, headers, body: bytes) -> tuple[int, str]:
        """Pick the code host's headers, then handle()."""
        return self.handle(headers.get("X-GitHub-Event", ""), headers.get("X-GitHub-Delivery", ""),
                           headers.get("X-Hub-Signature-256"), body)

    def handle(self, event: str, delivery: str, signature: str | None, body: bytes) -> tuple[int, str]:
        if not verify_signature(self.secret, body, signature):
            return 401, "bad signature"
        return self._deduped(delivery, body, lambda: self._dispatch(event, delivery, body))

    def _deduped(self, delivery: str, body: bytes, dispatch) -> tuple[int, str]:
        """Run dispatch() once per delivery (by id and by body digest), persisted across restarts."""
        self._intake.failed = self._intake.queued = False
        return self._sighted(delivery_keys(delivery, body), "duplicate delivery", dispatch)

    def _sighted(self, keys: list[str], duplicate: str, dispatch) -> tuple[int, str]:
        """dispatch(), unless one of these keys was seen before. If it wasn't acted on (the queue is full, or
        something failed on the way, #195), the keys are forgotten and the same event may come again."""
        try:
            first = self.state.first_sight(keys, self.clock())
        except (Away, Fenced):
            # The state adapter rolls back only keys this invocation inserted.
            # A timed-out duplicate or mutex waiter owns no old keys to remove.
            raise
        if not first:
            return 200, duplicate
        try:
            status, text = dispatch()
        except BaseException:
            self._forget(keys)
            raise
        if status >= 500 or self._intake.failed:
            self._forget(keys)
        return status, text

    def _forget(self, keys: list[str]) -> None:
        if self._intake.queued:  # its durable job owns these keys even if later publication fails
            return
        persistence = getattr(self.state, "persistence", None)
        if persistence and not persistence.accepting():
            persistence.forget_local(keys)
            return
        try:
            self.state.forget(keys)
        except (Away, Fenced):
            if persistence:
                persistence.forget_local(keys)
        except Exception:
            log.exception("couldn't forget a delivery that failed: sending it again will be a duplicate")

    def _stale(self, *stamps) -> str | None:
        """Why an event's own timestamps make it unacceptable (too old, in the future, missing)."""
        now = self.clock()
        parsed = [parse_time(s) for s in stamps]
        if not parsed or any(t is None for t in parsed):
            return "event has no readable timestamp"
        oldest, newest = min(parsed), max(parsed)
        if now - oldest > self.settings.max_event_age_minutes * 60:
            return f"stale event (older than {self.settings.max_event_age_minutes:g} minutes)"
        if newest - now > self.settings.max_clock_skew_seconds:
            return "event timestamp is in the future"
        return None

    def _dispatch(self, event: str, delivery: str, body: bytes) -> tuple[int, str]:
        try:
            payload = json.loads(body)
        except ValueError:
            return 400, "bad json"
        if not isinstance(payload, dict) or \
                (payload.get("repository") or {}).get("full_name", "").lower() != self.settings.repo.lower():
            return 202, "not this service's repo"
        if event == "ping":
            return 200, "pong"
        if event == "pull_request":
            return self._on_pull_request(payload, delivery)
        if event == "issue_comment":
            return self._on_comment(payload, delivery)
        return 202, f"ignored event {event}"

    def _on_pull_request(self, p: dict, delivery: str) -> tuple[int, str]:
        persistence = getattr(self.state, "persistence", None)
        pr = p["pull_request"]
        track = persistence and not self._stale(pr.get("updated_at"))
        if track:
            # Observation is not completion: exceptions after saw_head must leave retry intent.
            self._saw_change(pr["number"], pr["head"]["sha"], True, pending=True)
        result = self._pull_request(p, delivery)
        if track:
            pr = p["pull_request"]
            self._saw_change(pr["number"], pr["head"]["sha"],
                             p.get("action") != "closed" or result[0] >= 500, pending=result[0] >= 500)
        return result

    def _saw_change(self, number, sha, opened, *, pending=False):
        self.state.safety_put("change", str(number), dict(number=number, sha=sha, open=opened,
                                                       pending=pending, seen_at=self.clock()))
        if not opened:
            closed = sorted((r for r in self.state.safety_rows("change") if not r["open"]),
                            key=lambda row: row["seen_at"], reverse=True)
            for row in closed[500:]:
                self.state.safety_drop("change", str(row["number"]))

    def scan_changes(self):
        """Reconcile missed pushes and closes; never replay commands or infer closure from a partial list."""
        rows = self.vcs.open_change_events()
        present = set()
        known = {number: dict(number=number, sha=sha, open=True)
                 for number, sha in self.state.known_heads().items()}
        known.update({row["number"]: row for row in self.state.safety_rows("change")})
        complete = True
        for row in rows:
            try:
                number, sha = ((row["number"], row["head"]["sha"]) if self.vcs_kind == "github" else
                               (row["iid"], row["sha"]))
                present.add(number)
                if self.state.head_since(number, sha) is None or known.get(number, {}).get("pending"):
                    self._saw_change(number, sha, True, pending=True)
                    code, _ = self._scan_event(row, closed=False)
                    if code >= 500:
                        return False  # Leave its checkpoint pending; drain a queued job before resuming.
                self._saw_change(number, sha, True)
            except (Away, Fenced):
                raise
            except Exception:
                complete = False
                log.warning("open-change recovery: one change could not be handled; retrying later")
        for number, row in known.items():
            if row["open"] and number not in present:
                try:
                    current = self.vcs.get_change_request(number)
                    if not current.open:
                        code, _ = self._scan_event(dict(number=number, iid=number, head={"sha": current.head_sha},
                                                       sha=current.head_sha, user={"login": current.author}), closed=True)
                        if code >= 500:
                            return False
                except (Away, Fenced):
                    raise
                except Exception:
                    complete = False
                    log.warning("closed-change recovery: one change could not be read; retrying later")
        return complete

    def _scan_event(self, row, *, closed):
        row = dict(row)
        # Observation time is conservative for comment pinning: listing updated_at
        # may reflect unrelated activity, never proof that a comment saw this head.
        row["updated_at"] = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
        payload = dict(pull_request=row, action="closed" if closed else "synchronize", _scan=True)
        return self._on_pull_request(payload, "recovery-scan")

    def _scan_access(self, number):
        cr = self.vcs.get_change_request(number)
        return all(self.vcs.can_apply(user) for user in self.vcs.contributors(cr))

    def _pull_request(self, p: dict, delivery: str) -> tuple[int, str]:
        pr, action = p["pull_request"], p.get("action")
        number, sha, author = pr["number"], pr["head"]["sha"], pr["user"]["login"]
        # Every action, close included: a replayed `closed` would release an open PR's locks.
        stale = self._stale(pr.get("updated_at"))
        if stale:
            return 202, stale
        # When this head arrived, for pinning comments to the head their author saw (#12).
        self.state.saw_head(number, sha, parse_time(pr["updated_at"]))
        if action == "synchronize":  # whoever pushed: their approval of this PR won't count (#25)
            self.state.saw_pusher(number, (p.get("sender") or {}).get("login") or "", self.clock())
        if action == "closed":
            return self._enqueue(Job("unlock", number, sha, author, delivery=delivery))
        if action not in PLAN_ACTIONS:
            return 202, f"ignored pull_request.{action}"
        if not self.switches()["autoplan"]:
            return 202, "autoplan disabled"
        if pr.get("draft"):
            return 202, "draft: not planned"
        # A deleted fork has head.repo null: a fork all the same.
        if str((pr["head"].get("repo") or {}).get("full_name") or "").lower() != self.settings.repo.lower():
            return 202, "fork PRs are not planned"
        if not self.vcs.can_apply(author):
            self._say_waiting(number, sha, author)
            return 202, "waiting for /ferry plan"
        if p.get("_scan") and not self._scan_access(number):
            self._say_waiting(number, sha, author, who="contributors without access")
            return 202, "waiting for /ferry plan"
        # A push into a writer's PR by someone else (a bot or App with contents write, a user who lost
        # access) is that pusher's code: the plan rule applies to them too.
        pusher = (p.get("sender") or {}).get("login") or author
        if action == "synchronize" and pusher != author and not self.vcs.can_apply(pusher):
            self._say_waiting(number, sha, pusher, who="pushes from users")
            return 202, "waiting for /ferry plan"
        return self._enqueue(Job("plan", number, sha, author, delivery=delivery,
                                 base=str((pr.get("base") or {}).get("ref") or "")))

    def _on_comment(self, p: dict, delivery: str) -> tuple[int, str]:
        if p.get("action") != "created" or "pull_request" not in p.get("issue", {}):
            return 202, "not a new PR comment"
        user = p["comment"]["user"]["login"]
        if user == self.vcs.bot_username():
            return 202, "own comment"
        body = p["comment"].get("body") or ""
        parsed = classify_command(body)
        if parsed is None:  # only comments starting with /ferry are ferry's business
            return 202, "not a ferry command"
        kind, m = parsed
        stale = self._stale(p["comment"].get("created_at"), p["comment"].get("updated_at"))
        if stale:
            return 202, stale
        cid = p["comment"].get("id")
        if not _valid_id(cid):
            return 400, "comment id missing or malformed"
        if kind == "run":
            dispatch = lambda: self._on_command(p, m, delivery)  # noqa: E731
        else:
            dispatch = lambda: self._on_other_command(  # noqa: E731
                p["issue"]["number"], user, kind, m, body.strip().splitlines()[0], delivery, comment_id=cid)
        return self._once(self._comment_key("comment", self.settings.repo.lower(), cid), dispatch)

    def _say_refused(self, number: int, text: str) -> None:
        """Why ferry doesn't do what a comment asks. That is decided, whether or not the reply gets out (#195):
        if the same event came in again it could be decided otherwise, and an old apply would run."""
        try:
            self.vcs.post_note(number, text)
        except Exception as e:
            log.warning("couldn't tell #%s why its comment isn't acted on (%s): %s", number, type(e).__name__, text)

    # ---- /ferry unlock, /ferry help, and commands that don't parse (#30) -------------------------

    HELP_INTERVAL = 600  # at most one help reply per PR per 10 minutes: it can't make ferry spam

    def _on_other_command(self, number: int, user: str, kind: str, m, first_line: str,
                          delivery: str, comment_id: int = 0) -> tuple[int, str]:
        if kind == "release":
            return self._release_inventory(number, user, m)
        if kind in ("help", "bad"):
            now = self.clock()
            key = f"help:{self.settings.repo.lower()}:{number}:{int(now // self.HELP_INTERVAL)}"
            if not self.state.first_sight([key], now):
                return 202, "help already posted recently"
            try:
                self.vcs.post_note(number, render.help_comment(first_line if kind == "bad" else None))
            except BaseException:
                self._forget([key])
                raise
            return 202, "help posted" if kind == "help" else "not understood: help posted"
        # unlock: frees a lock other changes wait on, so it needs write access like plan and apply.
        if not self.vcs.can_apply(user):
            self._say_refused(number, f"`/ferry unlock` needs {self.access}; @{user} doesn't have it.")
            return 202, f"unlock refused: no {self.access}"
        return self._queue_unlock(number, user, m, delivery, comment_id)

    def _release_inventory(self, number, user, match):
        from .runs import clean_text
        if not self.vcs.can_apply(user):
            self._say_refused(number, "`/ferry release` refused: apply access is required.")
            return 202, "release refused"
        inventory = match.group(1)
        words = (match.group(2) or "").split(None, 1)
        code = words[0] if words else None
        reason = clean_text(words[1] if len(words) == 2 else "", 1024, spaces=True)
        unverified = reason == "--unverified" or reason.startswith("--unverified ")
        if unverified:
            reason = reason[len("--unverified"):].strip()
        why = None
        released = []
        cr = self.vcs.get_change_request(number)
        cfg = self._default_config()
        if not cr.open:
            why = "the change must be open"
        elif not reason:
            why = "a reason is required"
        elif not getattr(self.vcs, "is_human", lambda _: False)(user):
            why = "only a human account may release a block; bots are refused"
        elif cfg is None:
            why = "trusted inventory configuration is unavailable"
        else:
            try:
                allowed = cfg.apply_for(cfg.inventory(inventory).name).allowed_users
                if allowed and user not in allowed:
                    why = "not in apply.allowed_users for this inventory"
            except KeyError:
                why = "unknown inventory"
        with self._intake_lock(self.inventory_blocks.mutex):
            self.inventory_blocks.recover()
            rows = [r for r in self.state.blocks() if r["inventory"] == inventory]
            if why is None:
                rows, why = self.inventory_blocks.select_release(inventory, code)
            if why is None:
                why = self.inventory_blocks.release_refusal(rows, unverified=unverified)
            if why is None:
                for row in rows:
                    released.append(self.inventory_blocks.release(row, user, reason, verified=not unverified))
        certificate = self.inventory_blocks.certificate_note(rows)
        if why is not None:
            current = self.inventory_blocks.refusal(inventory)
            if current and current not in why:
                why += ". " + current
        text = (f"Inventory {render.inline(inventory)} block released "
                f"({self.inventory_blocks.release_evidence(released[0])}); reason: {render.inline(reason)}. Make a new plan before applying." if why is None else
                f"`/ferry release` refused: {why}.")
        if certificate:
            text += f" Note: {certificate}."
        if self.audit is not None and released:
            text += " Audit: " + ", ".join(
                f"[run]({self.audit.url(r['audit_id'])})" if self.audit.base_url else f"`{r['audit_id']}`"
                for r in released) + "."
            pending = {r["run_id"] for r in self.state.block_audit() if not r.get("audit_saved")}
            if any(r["run_id"] in pending for r in released):
                text += " The audit record is not stored yet."
        self.vcs.post_note(number, Redactor(values=list(self.startup_secret_values)).text(text))
        return 202, "inventory block released" if why is None else "release refused"

    def _queue_unlock(self, number, user, m, delivery, comment_id):
        # Not only on an open change: a closed one can still hold a lock that ferry didn't dare to free (#196).
        cr = self.vcs.get_change_request(number)
        # Through the queue: never while a plan or apply of this ferry runs, and in the job history.
        return self._enqueue(Job("unlock", number, cr.head_sha, user, m.group(1), delivery, pinned=True,
                                 comment_id=comment_id))

    def _on_command(self, p: dict, m, delivery: str) -> tuple[int, str]:
        number = p["issue"]["number"]
        action, inventory, named, limit = command_groups(m)
        opts = command_options(m)
        try:
            extra_vars = self._command_variables(action, opts)
        except ValueError as exc:
            self._say_refused(number, str(exc))
            return 202, f"{action} refused: bad extra variables"
        tags, skip_tags = opts.get("tags"), opts.get("skip-tags")
        bad_tags = self._tags_refusal(action, tags, skip_tags)
        if bad_tags:
            self._say_refused(number, bad_tags)
            return 202, f"{action} refused: bad tags"
        playbook = opts.get("playbook")
        bad_playbook = self._playbook_refusal(action, playbook)
        if bad_playbook:
            self.vcs.post_note(number, bad_playbook)
            return 202, f"{action} refused: bad --playbook"
        user = p["comment"]["user"]["login"]
        bad_limit = self._limit_refusal(action, limit)
        if bad_limit:  # before anything else: costs nothing, and says why
            self._say_refused(number, bad_limit)
            return 202, f"{action} refused: bad --limit"
        # Both commands need write access, checked here: a refused request never costs a checkout or
        # a credential (the engine checks again, along with every other apply gate).
        if not self.vcs.can_apply(user):
            self._say_refused(number, f"`/ferry {action}` needs write access to this repo; @{user} doesn't have it.")
            return 202, f"{action} refused: no write access"
        off = self._disabled(action)
        if off:
            self._say_refused(number, f"`/ferry {action}` didn't run: {off}.")
            return 202, f"{action} refused: disabled"
        cr = self.vcs.get_change_request(number)
        if not self._open_or_say(cr, action):
            return 202, f"{action} refused: {self.noun} is {cr.state}"
        sha = self._pin_head(cr, action, parse_time(p["comment"]["created_at"]), named)
        if sha is None:
            return 202, f"{action} refused: the head isn't the one commented on"
        return self._enqueue(Job(action, number, sha, user, inventory, delivery, pinned=True,
                                 comment_id=p["comment"]["id"], limit=limit, tags=tags, skip_tags=skip_tags,
                                 playbook=playbook, extra_vars=extra_vars),
                             change_url=cr.web_url)

    def _tags_refusal(self, action, tags, skip_tags):
        from .run_tags import validate_tags
        for flag, value in (("--tags", tags), ("--skip-tags", skip_tags)):
            if value is None:
                continue
            if action != "plan":
                return (f"`/ferry {action}` takes no `{flag}`: it applies exactly the tags and skip-tags "
                        "of the latest plan. To change task selection, run `/ferry plan` again.")
            try:
                validate_tags(value)
            except ValueError as e:
                return f"`/ferry plan` didn't run: invalid `{flag}`: {e}."
        return None

    def _command_variables(self, action, opts):
        if "extra-vars" in opts and action != "plan":
            raise ValueError(self._variables_apply_refusal(action))
        return variables.parse(opts.get("extra-vars"))

    @staticmethod
    def _variables_apply_refusal(action):
        return (f"`/ferry {action}` takes no `--extra-vars`: it applies exactly the extra variables "
                "of the latest plan. To change a value, run `/ferry plan` again.")

    def _remember_variables(self, job, value):
        if value is None:
            return
        job.extra_vars = value
        job.extra_vars_names = sorted(set(job.extra_vars_names or []) | set(value))
        if job.id:
            self.state.update_job(job.id, {"extra_vars": value, "extra_vars_names": job.extra_vars_names})
        text = (self._job_red or Redactor(values=list(self.startup_secret_values))).text(variables.typed(value))
        if job.page is not None and job.page.state.get("extra_vars") not in (None, text):
            text = job.page.state["extra_vars"] + "\n\n" + text
        self._page(job, "variables", text)

    def _playbook_refusal(self, action: str, playbook: str | None) -> str | None:
        """What to say to a `--playbook` ferry won't take, or None. Whether ferry.yaml lists it is checked
        in the job, before any lock or credential."""
        if playbook is None:
            return None
        import re
        bad = None if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}", playbook) else "must be a playbook name"
        if bad:
            return f"`/ferry plan` didn't run: `--playbook` {bad}. Got: {render.inline(playbook[:120])}"
        return None

    def _limit_refusal(self, action: str, limit: str | None) -> str | None:
        """What to say to a `--limit` ferry won't take (#102), or None. Apply applies exactly the plan's
        limit; a plan's pattern must pass limits.problem() (Ansible checks the rest in the job)."""
        if limit is None:
            return None
        if action != "plan":
            return (f"`/ferry {action}` takes no `--limit`: it applies exactly the limit of the latest plan, "
                    "which is what was reviewed. To change the limit, run `/ferry plan --limit PATTERN` "
                    "again (or `/ferry plan` for every host).")
        bad = limits_mod.problem(limit)
        if bad:
            return f"`/ferry plan` didn't run: {bad}. Got: {render.inline(limit[:120])}"
        return None

    @staticmethod
    def _comment_key(kind: str, where, cid: int) -> str:
        return f"{kind}:{where}:{cid}"

    def _once(self, key: str, dispatch) -> tuple[int, str]:
        """A comment triggers at most one job, whatever delivery id or bytes it arrives with (#37): a
        replay re-encoded under a fresh delivery id gets past the delivery dedupe, not this one."""
        return self._sighted([key], "duplicate comment", dispatch)

    def _open_or_say(self, cr, action: str) -> bool:
        """Commands run on open PRs only (as Atlantis): a closed one never sends another close event,
        so a plan's lock would never be released."""
        if cr.open:
            return True
        self._say_refused(cr.id, f"`/ferry {action}` didn't run: this {self.noun} is {cr.state}.")
        return False

    def _head_since(self, number: int, sha: str) -> float | None:
        """When `sha` became the head of `number` (GitHub: from the pull_request events ferry got)."""
        return self.state.head_since(number, sha)

    def _pin_head(self, cr, action: str, said_at: float, named: str | None,
                  payload_head: str | None = None) -> str | None:
        """The head a comment at `said_at` was about, if it's still the head; else note why and None."""
        head = cr.head_sha
        if named:
            if head.lower().startswith(named.lower()):
                return head
            why = f"the comment names `{named[:12]}`, but the {self.noun} head is `{head[:12]}`"
        elif payload_head and payload_head != head:
            why = f"the {self.noun} head moved from `{payload_head[:12]}` to `{head[:12]}` since the comment"
        else:
            since = self._head_since(cr.id, head)
            if since is not None and since < said_at:
                return head
            why = (f"the {self.noun} head `{head[:12]}` arrived after the comment" if since is not None else
                   f"ferry hasn't seen when the {self.noun} head `{head[:12]}` arrived, so it can't tell "
                   "whether the comment was about it")
        self._say_refused(cr.id, (
            f"`/ferry {action}` didn't run: {why}. Read the {self.noun}'s latest commits, then comment "
            f"again, or name the commit you read: `/ferry {action} --sha {head[:12]}`."))
        return None

    def _covering(self, job: Job) -> Job | None:
        """The queued or running plan that answers this request too. Only the newest overlapping job counts:
        don't reach past an unlock or a different plan. One whose first result is already out covers nobody:
        whoever asks now may have read it."""
        if job.action != "plan" or not job.sha:
            return None
        for other in reversed(self._pending.values()):
            if other.pr != job.pr or (other.inventory and job.inventory and other.inventory != job.inventory):
                continue
            if (other.action == "plan" and other.sha == job.sha and other.ack
                    and not other.answered
                    and (not other.inventory or other.inventory == job.inventory)
                    and (other.limit, other.tags, other.skip_tags, other.playbook, variables.identity(other.extra_vars))
                    == (job.limit, job.tags, job.skip_tags, job.playbook, variables.identity(job.extra_vars))):
                return other
            break
        return None

    def _share(self, job: Job, other: Job, change_url: str) -> bool:
        """Tell whoever asked which plan answers them. False if that can't be said: then their request is
        queued like any other, not dropped."""
        if not job.pinned:  # an automatic plan: nobody waits for an answer
            return True
        # Never edit an ack here: the worker may already have replaced it with a signed plan.
        anchor = "note_" if self.vcs_kind == "gitlab" else "issuecomment-"
        url = urllib.parse.quote(change_url, safe=":/%") if change_url.startswith(("https://", "http://")) else ""
        body = f"@{render.inline(job.user)}, [this plan]({url}#{anchor}{other.ack}) also covers your request."
        try:
            self.vcs.post_note(job.pr, Redactor(values=list(self.startup_secret_values)).text(body))
        except Exception as e:
            log.warning("couldn't link a shared plan on #%s (%s); queuing the request", job.pr, type(e).__name__)
            return False
        job.share_url = change_url
        other.shares.append(job)
        return True

    def _requeue_shares(self, job: Job, result: dict) -> None:
        """People were told this plan covers them. If it ended without planning what they asked for (it
        was skipped, or stopped at another inventory), their own request runs after all. An error is not
        retried: the comment they were linked to says what happened."""
        if result.get("result") == "error":
            return
        planned = result.get("inventories") or {}
        for ask in job.shares:
            if ask.inventory in planned or (not ask.inventory and planned):
                continue
            status, _ = self._enqueue(ask, change_url=ask.share_url)
            if status >= 500:
                why = "ferry is stopping" if self.stopping.is_set() else "the queue is full"
                self._report_not_run(ask, f"The plan that covered this request didn't run, and {why}. "
                                          "Comment again in a few minutes.")

    def _intake_lock(self, lock):
        persistence = getattr(self.state, "persistence", None)
        return persistence.wait_lock(lock) if persistence else lock

    def _enqueue(self, job: Job, *, change_url: str = "") -> tuple[int, str]:
        with self._intake_lock(self._enqueue_mutex):  # the only producer section: a job and its ack go in in the same order
            if self.stopping.is_set():
                return 503, STOPPING
            covering = self._covering(job)
            if covering and self._share(job, covering, change_url):
                return 202, "plan already queued or running"
            if self.jobs.full():
                log.warning("queue full (%s jobs): dropped %s for #%s", self.jobs.maxsize, job.action, job.pr)
                return 503, "queue full, try again later"
            self._seq += 1
            job.seq = self._seq
            job.received_ns = getattr(self._intake, "t", None) or 0
            job.queued_ns = tracing.now_ns()
            if self._acked(job):
                self._open_ack(job)
            elif job.action == "unlock":
                self._open_unlock(job)
            job.queued_at = self.clock()
            self._pending[job.seq] = job
            self.jobs.put_nowait(job)  # not full, and only this section puts
            self._intake.queued = True
        self.metrics.inc("ferry_jobs_queued_total", action=job.action)
        if job.ack:
            try:
                self._queued_statuses(job)
            except Away:
                log.warning("job %s is queued; S3 did not confirm its queued status", job.seq)
        if job.comment_id:
            try:
                self.vcs.react(job.pr, job.comment_id, "eyes")
            except Exception as e:  # best effort: a reaction is a courtesy
                log.info("couldn't react to the comment on #%s (%s)", job.pr, type(e).__name__)
        return 202, f"{job.action} queued"

    # ---- acks (#89) -----------------------------------------------------------------------------

    def _acked(self, job: Job) -> bool:
        """Jobs that say something on the change get an ack: plans, applies, `/ferry unlock`."""
        if not job.pr:
            return False
        if job.action == "unlock":
            return job.pinned
        # An automatic plan for a change into a branch ferry doesn't handle ends without a word: no ack
        # either. Bases from the last ferry.yaml loaded; the default branch before that.
        return job.action in COMMANDS and (job.pinned or not job.base or job.base in self._bases)

    def _ack_body(self, job: Job, state: str, note: str = "") -> str:
        if job.page is not None:
            url = self.audit.job_url(job.page.id)
            link = (f"Live: {url} (this job from here to its audit record)" if state in ("queued", "running")
                    else f"Details: {url}")
            note = f"{note}\n\n{link}" if note else link
        return render.ack_comment(job.action, job.inventory, job.sha, state, job.id or None, note,
                                  limit=job.limit, tags=job.tags, skip_tags=job.skip_tags, playbook=job.playbook)

    def _live_note(self, job: Job) -> str:
        """The ack's lines while a run is live (#156): its page, since when, the usual time, the first
        failure. Edited at most when a run starts and on the first failure."""
        red = self._job_red or Redactor(values=list(self.startup_secret_values))
        lines = []
        for inv, url, run in job.live:
            since = time.strftime("%H:%M UTC", time.gmtime(run.started))
            eta = run.meta.get("eta")
            usual = f" · usually {eta['usually']}" if eta else ""
            if job.page is not None:  # the job's link leads to the run (#198)
                lines.append(f"`{inv}` runs since {since}{usual}")
                continue
            what = f"`{inv}` " if not job.inventory else ""  # a job over several inventories names it
            lines.append(f"Live: {what}{url} (running since {since}{usual}; it becomes the audit record when the run ends)")
        if job.live_failed:
            lines.append(f"❌ 1 host failed so far: `{red.text(job.live_failed)}`")
        return "\n\n".join(lines)

    def _open_row(self, job: Job) -> dict:
        job.opened = self.clock()
        return {"action": job.action, "pr": job.pr, "sha": job.sha[:12] or None, "user": job.user or None,
                "inventory": job.inventory, "limit": job.limit, "tags": job.tags, "skip_tags": job.skip_tags,
                "started": job.opened, "trigger": "webhook", "playbook": job.playbook,
                "extra_vars": job.extra_vars, "extra_vars_names": job.extra_vars_names}

    def _open_ack(self, job: Job) -> None:
        """A row in the job history and the ack comment. Neither may stop the job: without an ack,
        its results are new comments, as before #89."""
        try:
            job.id = self.state.open_job(self._open_row(job))
        except Exception:
            if getattr(self.state, "persistence", None):
                raise
            log.exception("couldn't record queued job %s for #%s", job.action, job.pr)
        self._open_page(job)
        before = self._pending.values()  # _enqueue holds the mutex
        running = sum(j.running_at is not None for j in before)
        self._page(job, "queue", running, len(before) - running)
        self._confirm_pages()
        ahead = self.jobs.qsize()
        note = f"{ahead} job(s) ahead of it." if ahead else ""
        try:
            job.ack = self.vcs.post_note(job.pr, self._ack_body(job, "queued", note)).id
        except Exception as e:
            log.warning("couldn't post the ack on #%s (%s); the result will be a new comment",
                        job.pr, type(e).__name__)
            return
        if job.id:
            try:
                self.state.update_job(job.id, {"ack": job.ack})
            except Exception:
                log.exception("couldn't store the ack of job %s", job.id)

    def _open_unlock(self, job: Job) -> None:
        """The row of an unlock after a close or merge (#196). No other event comes for it, so a restart has
        to find it. Unsaved, it still runs, unless ferry stops first."""
        try:
            job.id = self.state.open_job({"action": "unlock", "pr": job.pr, "sha": job.sha[:12] or None,
                                          "user": job.user or None, "reason": CLOSED, "started": self.clock(),
                                          "trigger": "webhook"})
        except Exception:
            if getattr(self.state, "persistence", None):
                raise
            log.exception("couldn't save the unlock of closed #%s: a stop before it runs keeps its locks", job.pr)

    def recover_unlocks(self) -> None:
        """At startup: the unlocks after a close or merge that the last run of the service didn't get to."""
        self._left_unread = False
        try:
            with self._intake_lock(self._enqueue_mutex):
                mine = {j.id for j in [*self._pending.values(), *self._left]} | set(self._unclosed)
                for row in self.state.unfinished_jobs():
                    if row["reason"] != CLOSED or row["id"] in mine:
                        continue
                    self._seq += 1
                    job = Job("unlock", int(row["pr"]), str(row["sha"] or ""), row["user"] or "", id=row["id"],
                              seq=self._seq, queued_at=self.clock(), restored=True)
                    self._pending[job.seq] = job
                    self._left.append(job)
        except Exception:
            log.exception("couldn't read the unlocks left by the last run: trying again later")
            self._left_unread, self._left_at = True, self.clock() + self.LEFT_SECONDS

    LEFT_SECONDS = 60.0

    def _run_left(self) -> None:
        """The worker, between jobs: unlocks kept over a restart. Their close event is old by now, so unlike
        a fresh one it isn't believed when the change can't be read: it may be open again. Those that failed
        in this run come here too. None runs while an old plan or apply may still be going in the executor: the
        lock is what keeps an operator's run off the same hosts. The change is read after that wait."""
        if self.clock() < self._left_at:
            return
        if self._left_unread:
            self.recover_unlocks()
        if self.settings.executor_socket and not self._old_runs_over():
            if self._left and not self._left_waits:
                log.info("%d closed change(s) keep their locks until the executor is idle: a run from before the "
                         "restart may still be going", len(self._left))
            self._left_waits = bool(self._left)
            return
        left, self._left = self._left, []
        while left and not self.stopping.is_set():
            job = left.pop(0)
            try:
                job.still_open = self.vcs.get_change_request(job.pr).open
            except Exception as e:
                if is_not_found(e):
                    job.still_open = False
                else:
                    log.warning("#%s was closed before the restart, but can't be read now (%s): its locks stay, "
                                "trying again later", job.pr, type(e).__name__)
                    self._left.append(job)
                    if getattr(e, "status", None) is None:
                        break  # no answer at all: don't wait for each of the others too
                    continue
            with self._intake_lock(self._enqueue_mutex):
                self._active = job
            self.run_job(job)
        self._left += left
        self._left_at = self.clock() + self.LEFT_SECONDS

    def _queued_statuses(self, job: Job) -> None:
        """`pending: queued` for the inventories this job will run, where ferry knows them (#89)."""
        if job.action not in COMMANDS:
            return
        known = self._inventories
        for inv in ([job.inventory] if job.inventory else known):
            if inv in known:
                self._post_status(job.sha, job.action, inv, "pending", "queued", job)

    # ---- a job's own page (#198) ------------------------------------------------------------------
    # One link per job, in its first comment and on its statuses: job_page.JobPage behind it. Without
    # audit storage there is none, and comments and statuses are as before.

    def _open_page(self, job: Job) -> None:
        if self.live is None or self.audit is None or job.page is not None or job.action not in COMMANDS:
            return
        try:
            job.page = self.live.open_job(
                {"job": job.id or None, "row": job.opened, "action": job.action, "repo": self.audit.repo, "change": job.pr,
                 "sha": job.sha, "user": job.user, "inventory": job.inventory, "limit": job.limit,
                 "tags": job.tags, "skip_tags": job.skip_tags,
                 **({"extra_vars": Redactor(values=list(self.startup_secret_values)).text(variables.typed(job.extra_vars))}
                    if job.extra_vars is not None else {})}, self.audit.base_path)
        except Exception:  # no page, no link: the job runs as it would without audit storage
            log.exception("couldn't open the page of job %s for #%s", job.id, job.pr)

    def _page(self, job: Job | None, what: str, *args, **kw) -> None:
        """Tell a job's page something. The page never stops a job."""
        if job is None or job.page is None:
            return
        try:
            getattr(job.page, what)(*args, **kw)
        except Exception:
            log.exception("job page %s: %s not shown", job.page.id, what)

    def _tell_queue(self) -> None:
        """The waiting jobs' pages say how many are ahead of them."""
        with self._intake_lock(self._enqueue_mutex):
            jobs = list(self._pending.values())
        running, waiting = sum(j.running_at is not None for j in jobs), 0
        for j in jobs:
            if j.running_at is None:
                self._page(j, "queue", running, waiting)
                waiting += 1

    def _confirm_pages(self):
        """A linked page is an acknowledgement: its metadata must survive takeover."""
        persistence = getattr(self.state, "persistence", None)
        if persistence:
            persistence.persist()

    def _status_link(self, job: Job | None, inv: str, state: str) -> str | None:
        """Where a job's status leads: a finished one to its inventory's record, any other to the job."""
        if job is None or job.page is None:
            return None
        rid = job.page.record(inv) if state not in ("pending", "running") else None
        return self.audit.url(rid) if rid else self.audit.job_url(job.page.id)

    def _settle(self, job: Job, inv: str, ok: bool, reasons: list[str], out=None) -> None:
        """An inventory of the job is done: its record, or why it has none, as the change is told."""
        if job.page is None:
            return
        red = self._job_red or Redactor(values=list(self.startup_secret_values))
        reasons = [red.text(str(r)) for r in reasons]
        if out is not None and out.run is not None:
            extra = out.extra or {}
            rid = (extra.get("audit") or {}).get("id")
            missing = [] if rid else ["It ran, but its record couldn't be stored. The result is in the change's comment."]
            blocked = self.inventory_blocks.refusal(inv) if job.action == "apply" else None
            if blocked:
                return self._page(job, "settle", inv, "blocked", [blocked, *missing], run=rid)
            if extra.get("unsaved") is not None:  # the record says how Ansible ended, not this (#194)
                return self._page(job, "settle", inv, "unsaved", [render.unsaved_text(inv, extra["unsaved"], red), *missing],
                                  run=rid, verdict=render.UNSAVED_WORD if extra.get("ok") else None)
            return self._page(job, "settle", inv, "record" if rid else "unrecorded", missing, run=rid)
        if ok:
            nothing = ("Nothing to plan: no host is affected by this change." if job.action == "plan" else
                       "Nothing to apply: no host is affected.")
            return self._page(job, "settle", inv, "nothing", reasons or [nothing])
        self._page(job, "settle", inv, "refused", reasons)

    def _page_reason(self, job: Job, text: str) -> None:
        """What the change is told in place of a result, for the job's page."""
        red = self._job_red or Redactor(values=list(self.startup_secret_values))
        self._page(job, "tell", red.text(text))

    def _end_page(self, job: Job, result: dict) -> None:
        if job.page is None:
            return
        outcomes, why = result.get("inventories") or {}, ""  # `why` counts where the change was told nothing else
        for inv, o in outcomes.items():
            if inv != "*":
                self._settle(job, inv, o["ok"], o["reasons"])
            else:
                why = "\n".join(f"- {r}" for r in o["reasons"])
        if result.get("skipped") is True:
            why = self._skipped_why(result)
        elif not outcomes and result["result"] != "ok":
            why = NO_RESULT
        red = self._job_red or Redactor(values=list(self.startup_secret_values))
        self._page(job, "end", result["result"], red.text(why))

    def _find_page(self, job: Job) -> None:
        """The page of a job from before a restart (`job.sha` is the state file's short one). Job numbers start
        again when the state file is lost: the time its row was opened must match too."""
        if self.live is None or self.audit is None or not job.id:
            return
        try:
            for pid, page in self.audit.store.live_jobs_of(job.id):
                if (page["row"], page["action"], page["change"]) == (job.opened, job.action, job.pr) \
                        and str(page["sha"]).startswith(job.sha):
                    job.page = self.live.adopt_job(pid, self.audit.base_path)
                    return
        except Exception:
            log.exception("couldn't find the page of job %s", job.id)

    def _recover_pages(self) -> None:
        """After the jobs of the last run: a page that is still open. Its job may be open too, because the change
        can't be read or told yet: then the page says that, and nothing else. Or the job is closed, and only the
        page's own end wasn't saved."""
        self._pages_left = False
        if self.live is None or self.audit is None:
            return
        try:
            with self._intake_lock(self._enqueue_mutex):  # a page opens under it, and its job is pending from then on
                mine = {j.page.id for j in self._pending.values() if j.page is not None}
                left = [p for p in self.audit.store.live_jobs_unended() if p["id"] not in mine]
            if not left:
                return
            try:
                waiting = {r["id"]: r for r in self.state.unfinished_jobs()}
                closed = {r["id"]: r for r in self.state.jobs(self.state.job_history)}
            except Exception:  # which jobs are open isn't known: no page is closed, and the worker asks again
                log.exception("couldn't read the jobs of %d open job page(s): trying again later", len(left))
                self._pages_left, waiting, closed = True, None, None
            for p in left:
                page, s = self.live.adopt_job(p["id"], self.audit.base_path), p["state"]
                number = s["job"]
                if waiting is None or (number in waiting and waiting[number]["started"] == s["row"]):
                    page.hold("◌ Checking", CHECKING)
                    continue
                # A closed row has the time its job started, not when it was opened: never before its page.
                row = (closed or {}).get(number)
                if row and (row["action"], row["pr"]) == (s["action"], s["change"]) \
                        and str(s["sha"]).startswith(row["sha"] or "-") \
                        and (row["started"] == s["row"] or (row["started"] or 0) >= s["opened"]) \
                        and self.audit.store.live_jobs_of(number)[0][0] == p["id"]:
                    page.end(row["result"], PAGE_LOST)
                else:
                    page.end("interrupted", "ferry restarted before this job finished.")
        except Exception:
            self._pages_left = True  # the worker asks again
            log.exception("couldn't close the job pages of the last run: trying again later")

    def _edit_ack(self, job: Job, body: str) -> bool:
        """Replace the ack's body; False (and the ack forgotten) if the code host won't."""
        persistence = getattr(self.state, "persistence", None)
        if not job.ack or (persistence and (persistence.failure or job.id in persistence.old_jobs)):
            return False
        self._confirm_pages()
        try:
            self.vcs.edit_note(job.pr, job.ack, body)
            return True
        except Exception as e:
            log.warning("couldn't edit the ack on #%s (%s%s); posting a new comment instead", job.pr,
                        type(e).__name__, f", HTTP {e.status}" if getattr(e, "status", None) else "")
            job.ack = 0
            return False

    def _post_result(self, job: Job, cr_id: int, body: str):
        """What a running job says on its change: the first result replaces the ack, unless a comment
        posted since the ack would then be newer than it (see _fence). Everything else, and an edit
        the code host refuses, is a new comment."""
        if cr_id == job.pr:
            job.answered = True  # before the post: whoever reads it and asks again gets a new plan
        if cr_id == job.pr and job.ack and not job.ack_used and job.seq > self._fence.get(cr_id, 0):
            if self._edit_ack(job, body):
                job.ack_used = True
                return Note(job.ack, self.vcs.bot_username(), body)
        self._confirm_pages()
        note = self.vcs.post_note(cr_id, body)
        if cr_id == job.pr:
            job.posted = True
        self._fence[cr_id] = self._seq  # read after the post: every ack older than it is fenced
        return note

    def _learn(self, cfg) -> None:
        """What acks and "queued" statuses need to know of ferry.yaml before a job loads it."""
        self._inventories = tuple(i.name for i in cfg.inventories)
        self._bases = frozenset({self.settings.default_branch, *cfg.base_branches})

    def _start_ack(self, job: Job) -> None:
        """Save that the job runs, then say so where there is an ack. Unsaved, a restart would say "Nothing ran"
        over a run, so a plan or an apply doesn't start (#197). An unlock does: it runs nothing against hosts."""
        try:
            if not job.id:  # its row couldn't be written when it was queued
                job.id = self.state.open_job(self._open_row(job))
            self.state.update_job(job.id, {"result": "running", "ack": job.ack or None,
                                           "apply_tracked": job.action == "apply"})
            job.saved = True
        except Exception as e:
            log.exception("couldn't save that job %s (%s for #%s) runs", job.id or "without a row", job.action, job.pr)
            if job.action in COMMANDS:
                raise NotSaved("ferry couldn't write its state file") from e
        self._open_page(job)  # it had none if ferry.yaml took this base branch since it was queued
        self._page(job, "begin", job.id, job.opened)
        if job.ack:
            self._edit_ack(job, self._ack_body(job, "running"))
        for inv in ([job.inventory] if job.inventory else self._inventories):
            if job.action in COMMANDS and inv in self._inventories:
                self._status(job.sha, job.action, inv, "running", "running")

    def _close_ack(self, job: Job, result: dict) -> None:
        """An ack no result replaced says how the job ended."""
        if not job.ack or job.ack_used:
            return
        if job.posted:
            body = self._ack_body(job, "done", "The result is in the comment below.")
        elif result.get("skipped") is True and not job.pinned:
            body = self._ack_body(job, "skipped", self._skipped_why(result))
        elif result.get("result") == "ok":
            body = self._ack_body(job, "done")
        else:
            body = self._ack_body(job, "stopped", NO_RESULT)
        self._edit_ack(job, body)

    def _skipped_why(self, result: dict) -> str:
        why = ("automatic plans were switched off while it waited" if result.get("error") == "autoplan disabled"
               else f"the {self.noun} moved on, was closed, or isn't one ferry plans")
        return f"Nothing ran: {why}."

    # ---- jobs a restart left behind (#89, #194) --------------------------------------------------
    # A row that never finished doesn't say how far its job got: ferry may have died before it ran, in
    # the middle of it, or after its result was posted. The change knows: a result ends in a signed
    # marker that names its job (`job`), and the job's last one also says how the job ended (`end`).
    # So read the change first, and overwrite only what still is an ack ("queued", "running").

    REREAD_SECONDS = 60.0
    RETIRE_SECONDS = 3600.0

    def recover_acks(self, only: set[int] | None = None) -> None:
        """At startup: close the jobs the last run of the service queued or started but never finished,
        with the result they posted, or as errors. A change that can't be read keeps its comments and
        rows as they are; the worker asks again (`only`: those rows)."""
        try:
            self.inventory_blocks.recover()
            self.inventory_blocks.reconcile()
            # Asking whether changes are closed costs a request per change with a plan: once an hour is enough.
            retire = self.clock() >= self._retire_at
            self.inventory_blocks.maintain(closed=retire)
            if retire:
                self._retire_at = self.clock() + self.RETIRE_SECONDS
            with self._intake_lock(self._enqueue_mutex):  # this ferry's own jobs, taken while it waited for the last one, are fine
                mine = {j.id for j in self._pending.values()} | set(self._unclosed)
                rows = [r for r in self.state.unfinished_jobs() if r["id"] not in mine and r["reason"] != CLOSED
                        and (only is None or r["id"] in only)]
        except Exception:
            log.exception("couldn't read unfinished jobs: trying again later")
            self._unread, self._reread_at = only, self.clock() + self.REREAD_SECONDS
            self._recover_pages()
            return
        changes: dict[int, list[Note] | None] = {}  # ferry's own comments, oldest first; None: unreadable
        unread = set()
        for row in rows:
            pr = int(row["pr"] or 0)
            if pr and pr not in changes:
                changes[pr] = self._own_notes(pr)
            notes = changes[pr] if pr else []
            if notes is None:
                unread.add(row["id"])
                log.warning("job %s (%s for #%s) didn't finish before the restart, and its comments can't be "
                            "read: nothing changed, trying again later", row["id"], row["action"], pr)
                continue
            current = self._current
            try:
                self._recover_job(row, notes)
            except Exception:  # one job never keeps the others, or the service, from starting
                unread.add(row["id"])
                log.exception("couldn't close job %s: trying again later", row["id"])
            finally:
                self._current = current
        self._unread, self._reread_at = unread, self.clock() + self.REREAD_SECONDS
        self._recover_late_statuses()
        self._recover_pages()

    def _own_notes(self, pr: int) -> list[Note] | None:
        """ferry's comments on a change; [] if the change is gone; None if that can't be told now."""
        try:
            bot = self.vcs.bot_username()
            return [n for n in self.vcs.list_notes(pr) if n.author == bot]
        except Exception as e:
            if is_not_found(e):
                return []
            log.warning("couldn't read the comments of #%s (%s)", pr, type(e).__name__)
            return None

    def _recover_job(self, row: dict, notes: list[Note]) -> None:
        job = Job(row["action"] or "", int(row["pr"] or 0), str(row["sha"] or ""), row["user"] or "",
                  inventory=row["inventory"], id=row["id"], ack=int(row["ack"] or 0), limit=row["limit"],
                  tags=row["tags"], skip_tags=row["skip_tags"], opened=row["started"], playbook=row.get("playbook"),
                  extra_vars=row.get("extra_vars"), extra_vars_names=row.get("extra_vars_names"))
        if job.pr and job.sha and len(job.sha) < 40:
            candidates = {m.get("sha") for note in notes
                          for kind, m in [render.trusted_marker(note.body, self.marker_key()) or (None, {})]
                          if kind in COMMANDS and isinstance(m.get("sha"), str)
                          and m["sha"].startswith(job.sha) and len(m["sha"]) >= 40}
            if not candidates:
                head = self.vcs.get_change_request(job.pr).head_sha
                if head.startswith(job.sha):
                    candidates.add(head)
            if len(candidates) == 1:
                job.sha = candidates.pop()
        self._find_page(job)
        self._current = job  # its statuses link its page and its records (#198)
        ack = next((n for n in notes if n.id == job.ack), None)
        shows = render.ack_state(ack.body) if ack else None
        if job.action == "apply" and getattr(self.state, "persistence", None):
            existing = [m for _, m in self._results_of(job, float(row["started"] or 0), notes)]
            known = {m.get("run_id") for m in existing}
            completions = []
            persistence = self.state.persistence
            for result in self.state.safety_rows("result"):
                if result.get("job") != job.id or not str(result.get("sha", "")).startswith(job.sha):
                    continue
                # Unreachable evidence is not missing evidence: let recover_acks retain
                # this unfinished job for its bounded retry instead of finalizing unknown.
                compact = self.inventory_blocks.compact_result(result, strict=True)
                if compact:
                    with self.inventory_blocks.mutex, persistence.mutation():
                        self.inventory_blocks._merge_deferred(result, {
                            **compact, "audit": {"id": result.get("audit_id")}})
                    if compact["run_id"] not in known:
                        completions.append(compact)
            expected = {job.inventory} if job.inventory else None
            if expected is None and (completions or existing):
                cfg = self._default_config()
                expected = {inv.name for inv in cfg.inventories} if cfg else None
            aggregate = {m["inventory"]: m for m in [*existing, *completions]}
            if any("playbook" in m for m in aggregate.values()):
                # Named projects: the job is complete with a result of every selected one, not of the inventory.
                batch = self._project_batch(job, float(row["started"] or 0), notes, [(None, m) for m in existing])
                aggregate = {(m["inventory"], m.get("playbook")): m for m in [*existing, *completions]}
                expected = (set(self._project_pairs(batch)) - set(self._project_pairs(batch, "completed_projects"))
                            if batch else None)
            complete = expected is not None and expected == set(aggregate)
            terminal = any(m.get("end") in RESULTS for m in existing)
            if complete and not completions and not terminal:
                completions = [dict(next(reversed(aggregate.values())))]
            for index, compact in enumerate(completions):
                marker = {k: v for k, v in compact.items() if k != "marker"}
                if complete and not terminal and index == len(completions) - 1:
                    marker["end"] = "ok" if all(m.get("ok") is True for m in aggregate.values()) else "failed"
                text = (f"Recovered apply result from durable execution evidence for `{marker['inventory']}`: "
                        f"clean={marker['ok']}, Ansible ended by itself={marker['ended']}. "
                        + ((self.inventory_blocks.refusal(marker['inventory']) or "") + " "
                           if not marker['ended'] else "")
                        + "This is execution evidence, not a reconstructed full audit report.\n\n" +
                        render.marker("apply", marker, self.marker_key()))
                self._confirm_pages()
                note = self.vcs.post_note(job.pr, text)
                notes = [*notes, note]
        done = self._results_of(job, float(row["started"] or 0), notes)
        batch = self._project_batch(job, float(row["started"] or 0), notes, done)
        if batch is not None:
            self._recover_project_job(job, shows, done, batch, notes)
            return
        for note, m in done:
            self._settle(job, m["inventory"], bool(m.get("clean" if job.action == "plan" else "ok")), [],
                         Outcome(True, job.action, run=None if m.get("noop") else RunResult(0), extra=m))
            for name in m.get("not_run") or []:
                self._page(job, "settle", name, "notrun", [f"`{m['stopped_by']}` {self._stopped_why(m)}"])
            self._recover_statuses(job, m, notes)
        end = self._ended(job, [m for _, m in done])
        fields: dict = {"result": end or "error", "cause": self._recovered_cause(end, [m for _, m in done])}
        again = f"Check the service log, then run `/ferry {job.action}` again."
        if job.action == "apply":
            blocked = {r["inventory"] for r in self.state.blocks()
                       if r.get("job") == job.id or r["inventory"] == job.inventory}
            instructions = [self.inventory_blocks.refusal(inv) for inv in sorted(blocked)]
            if any(instructions):
                again = " ".join(text for text in instructions if text)
        elif job.action == "plan":  # Ansible may have outlived the former ferry (S3)
            left = sorted({r["inventory"] for r in self.state.blocks() if r.get("job") == job.id and r.get("left_running")})
            again = " ".join([again, *filter(None, map(self.inventory_blocks.refusal, left))])
        self.state.safety_put("job_recovery", str(job.id),
                              dict(job=job.id, result=fields["result"], reason=again))
        if end:
            self._say_not_run(job, done, notes)
            if shows in ("queued", "running"):  # as _close_ack does
                self._edit_ack(job, self._ack_body(job, "done", "The result is in the comment below."))
            picked = [(m.get("tags"), m.get("skip_tags")) for _, m in done]
            if job.action == "apply" and len(set(picked)) == 1:  # the plan's selection, as at a normal end
                fields["tags"], fields["skip_tags"] = picked[0]
            self._page(job, "end", end)
            log.info("job %s (%s for #%s) had posted its result before the restart: %s", job.id, job.action,
                     job.pr, end)
        else:
            if done:
                got = ", ".join(f"`{m['inventory']}`" for _, m in done)
                self._say_stopped(job, shows, notes, "ferry restarted while this job ran. Its results so far "
                                  f"stand: {got}. ferry has none for any other inventory, where it may have "
                                  f"stopped part-way. {again}")
            elif ack is not None and shows not in ("queued", "running"):
                # Something else took the ack's place: a refusal, an error, or text that isn't signed.
                if row["result"] == "running" and shows is None:
                    self._say_stopped(job, shows, notes, "ferry restarted before it closed this job. The job's "
                                      "comment above doesn't end in a result that ferry can confirm; if it doesn't "
                                      f"say that nothing ran, the job may have stopped part-way. {again}")
                else:  # the comment has the job's end, and nothing is added to it: the page points there
                    self._page(job, "end", {"done": "ok", "skipped": "skipped", "stopped": "stopped"}.get(shows, "error"),
                               PAGE_LOST)
            elif row["result"] == "running" or shows == "running":
                self._say_stopped(job, shows, notes, "ferry restarted while this job ran, so it may have "
                                  f"stopped part-way. {again}")
            else:
                self._say_stopped(job, shows, notes, "ferry restarted before this job ran. Nothing ran: comment "
                                  f"`/ferry {job.action}` to run it.")
            log.warning("job %s (%s for #%s) didn't finish before the restart", job.id, job.action, job.pr)
        if job.action == "apply":
            self._say_untracked(job, [m for _, m in done], notes)
        if not end:
            self._end_recovered_statuses(job, row, [m for _, m in done], notes)
        self.state.update_job(job.id, fields)
        self.state.safety_drop("job_recovery", str(job.id))

    def _project_batch(self, job: Job, opened: float, notes: list[Note], done) -> dict | None:
        """Only signed metadata from this job identifies its selected inventory/project pairs."""
        for note in notes:
            kind, meta = render.trusted_marker(note.body, self.marker_key()) or (None, {})
            if (kind == "project_batch" and meta.get("job") == job.id and meta.get("action") == job.action
                    and isinstance(meta.get("at"), (float, int)) and meta["at"] >= opened
                    and job.sha and str(meta.get("sha") or "").startswith(job.sha)):
                return meta
        # A signed result carries the same selection if its separate batch comment is unavailable.
        return next((meta for _, meta in done if meta.get("projects") and meta.get("playbook")), None)

    @staticmethod
    def _project_pairs(meta: dict, key: str = "projects") -> list[tuple[str, str]]:
        return [(item["inventory"], item["playbook"]) for item in meta.get(key, [])
                if isinstance(item, dict) and isinstance(item.get("inventory"), str)
                and isinstance(item.get("playbook"), str)]

    def _recover_project_job(self, job: Job, shows, done, batch: dict, notes: list[Note]) -> None:
        """Close a named batch only after accounting for every selected project; never execute it."""
        expected = self._project_pairs(batch)
        finished = {(meta.get("inventory"), meta.get("playbook")) for _, meta in done}
        named = {pair for _, meta in done for pair in self._project_pairs(meta, "not_run_projects")}
        # Skipped nothing-to-apply pairs are signed together with the batch selection.
        accounted = finished | named | set(self._project_pairs(batch, "completed_projects"))
        end = self._ended(job, [meta for _, meta in done]) if set(expected) <= accounted else None
        page_results = {}
        for _, meta in done:
            self._recover_statuses(job, meta, notes)
            inv = meta["inventory"]
            previous = page_results.get(inv)
            ok_key = "clean" if job.action == "plan" else "ok"
            # Execution beats a noop; a failed or unsaved execution beats a clean sibling.
            priority = (bool(meta.get("audit")), not meta.get(ok_key) or meta.get("unsaved") is not None)
            if previous is None or priority >= (
                    bool(previous.get("audit")), not previous.get(ok_key) or previous.get("unsaved") is not None):
                page_results[inv] = meta
        for inv, meta in page_results.items():
            self._settle(job, inv, bool(meta.get("clean" if job.action == "plan" else "ok")),
                         meta.get("reasons", []), Outcome(True, job.action,
                         run=RunResult(0) if meta.get("audit") else None, extra=meta))
        missing = [pair for pair in expected if pair not in finished
                   and pair not in self._project_pairs(batch, "completed_projects")]
        reference = {**batch, "at": max([batch["at"], *[meta["at"] for _, meta in done]])}
        if missing and self.settings.commit_status:
            # An inventory with no result is still part of this interrupted batch. A write that fails leaves the
            # job open, so it's tried again.
            with self._retry_recovery_statuses():
                self._recover_project_statuses(job, reference, notes, batch_wide=True)
        recovery_note = ""
        with self._enqueue_mutex:
            if missing:
                pending = [f"{inv}/{name}" for inv, name in missing if not self._newer(job, reference, inv, notes)]
                if pending:
                    names = ", ".join(render.inline(name) for name in pending)
                    blocked = [self.inventory_blocks.refusal(inv) for inv in sorted({inv for inv, _ in missing})
                               ] if job.action == "apply" else []
                    recovery_note = (f"{names}: no final result for this job; ferry may have stopped part-way. "
                                     + (" ".join(filter(None, blocked)) or "Plan and apply those projects again."))
                    self._say_once(job.pr, f"### ferry {job.action}: projects not run to completion\n\n"
                                   + recovery_note, notes)
        if shows in ("queued", "running"):
            self._edit_ack(job, self._ack_body(job, "done" if end else "stopped",
                           "The results are in the comments below." if end else
                           "ferry restarted before every selected project reported a result; see the comments below."))
        self.state.update_job(job.id, {"result": end or "error",
                                       "cause": self._recovered_cause(end, [m for _, m in done])})
        self._page(job, "end", end or "interrupted", recovery_note, note=recovery_note)

    def _recover_project_statuses(self, job: Job, meta: dict, notes: list[Note], *, batch_wide=False) -> None:
        """Use current trusted configuration and the change's code, without credentials or a runner."""
        main, _ = self.workspace.main(self.settings.default_branch)
        cfg = config_mod.load(main / "ferry.yaml")
        if not cfg.playbooks:
            return
        sha = meta["sha"]
        try:
            checkout = self.workspace.pull_request(job.pr, sha)
        except CheckoutError:
            # A pushed-away ref cannot be recovered, but the interrupted job still needs
            # its comment and closing row. Network failures at the same head remain retryable.
            if self.vcs.get_change_request(job.pr).head_sha != sha:
                return
            raise
        try:
            engine = Engine(cfg, checkout, _NoRunner(), self.vcs, self.locks, clock=self.clock,
                            default_branch=self.settings.default_branch, marker_key=self.marker_key(),
                            config_from_default_branch=True)
            invs = ([meta["inventory"]] if not batch_wide and meta.get("inventory") in [inv.name for inv in cfg.inventories]
                    else list(dict.fromkeys(inv for inv, _ in self._project_pairs(meta))))
            for inv in invs:
                with self._enqueue_mutex:
                    if self._newer(job, meta, inv, notes):
                        continue
                    if job.action == "plan":
                        name = None if batch_wide else meta.get("playbook")
                        if name:
                            self._status(sha, "plan", f"{inv}/{name}",
                                         "success" if meta.get("clean") else "failure", "recovered project result")
                        complete, missing = engine.project_plan_gate(job.pr, sha, inv)
                        self._status(sha, "plan", inv, "success" if complete else "failure",
                                     "affected automatic playbooks planned" if complete else "missing or failed: " + ", ".join(missing))
                    outcome = Outcome(bool(meta.get("ok")), job.action, extra=meta)
                    self._apply_status(sha, inv, outcome, meta.get("user") or job.user, pr=job.pr, engine=engine)
        finally:
            self.workspace.discard(checkout)

    def _results_of(self, job: Job, opened: float, notes: list[Note]) -> list[tuple[Note, dict]]:
        """The results job got out: signed by this ferry, of its action, commit and inventory, and naming
        the job. `at` rules out a job of the same number from before the state file was lost."""
        out = []
        for note in notes:
            kind, m = render.trusted_marker(note.body, self.marker_key()) or (None, {})
            if kind != job.action or not isinstance(m.get("at"), (int, float)) or m["at"] < opened:
                continue
            # Up to 0.18.2 a marker named no job. Only the ack is surely the job's own comment then.
            if (m["job"] != job.id) if "job" in m else (note.id != job.ack):
                continue
            if job.inventory and m.get("inventory") != job.inventory:
                continue
            if kind != "unlock" and not (job.sha and str(m.get("sha") or "").startswith(job.sha)):
                continue
            out.append((note, m))
        return out

    @staticmethod
    def _recovered_cause(end: str | None, markers: list[dict]) -> str | None:
        """Why, as far as the posted results say it: they carry no cause, and up to 0.23.0 a named project's
        refusal says "failed" too, with its reasons."""
        if end in ("ok", "skipped"):
            return None
        if end is None:
            return "restarted"
        if any(m.get("unsaved") is not None for m in markers):
            return "state_not_saved"
        failed = [m for m in markers if not m.get("clean", m.get("ok")) and not m.get("reasons")]
        return why_mod.of_record(failed[0]) if end == "failed" and failed else why_mod.OTHER

    def _ended(self, job: Job, markers: list[dict]) -> str | None:
        """How the job ended (one of RESULTS), if its last result is among these; else None."""
        for m in markers:
            if m.get("end") in RESULTS:
                return m["end"]
        if len(markers) == 1 and "job" not in markers[0]:  # up to 0.18.2
            [m] = markers
            cfg = None if job.inventory else self._default_config()
            if job.inventory or (cfg and [i.name for i in cfg.inventories] == [m.get("inventory")]):
                return "ok" if m.get("clean" if job.action == "plan" else "ok", job.action == "unlock") else "failed"
        return None

    def _default_config(self):
        """The default branch's ferry.yaml, or None if it can't be had now."""
        try:
            main_dir, _ = self.workspace.main(self.settings.default_branch)
            return config_mod.load(main_dir / "ferry.yaml")
        except Exception as e:
            log.warning("couldn't load ferry.yaml to close the jobs of the last run (%s)", type(e).__name__)
            return None

    @contextmanager
    def _retry_recovery_statuses(self):
        previous = getattr(self._status_recovery, "strict", False)
        self._status_recovery.strict = True
        try:
            yield
        finally:
            self._status_recovery.strict = previous

    def _recover_statuses(self, job: Job, m: dict, notes: list[Note]) -> None:
        with self._retry_recovery_statuses():
            self._restore_result_statuses(job, m, notes)

    def _end_recovered_statuses(self, job, row, markers, notes):
        """End only the missing inventory statuses, never a newer job's status."""
        if not self.settings.commit_status or job.action not in COMMANDS or not job.pr or not job.sha:
            return
        covered = {m["inventory"] for m in markers}
        covered.update(inv for m in markers for inv in m.get("not_run") or [])
        claims = [claim for claim in self.state.safety_rows("status_claim")
                  if claim["job"] == job.id and claim["action"] == job.action]
        if job.inventory:
            inventories = [job.inventory]
        elif claims:
            inventories = sorted({claim["inventory"] for claim in claims})
        else:
            cfg = self._default_config()
            if cfg is None:
                raise NotSaved("trusted configuration unavailable for status recovery")
            inventories = [inv.name for inv in cfg.inventories]
        ran = row["result"] == "running"
        description = ("ferry restarted while this ran; check the job and inventory block" if ran else
                       "ferry restarted before this ran; nothing ran")
        state = "failure" if job.action == "apply" else "error" if ran else "canceled"
        with self._retry_recovery_statuses(), self._intake_lock(self._enqueue_mutex):
            for inv in inventories:
                if inv not in covered and not self._newer(job, {"at": row["started"] or 0}, inv, notes):
                    claim = next((claim for claim in claims if claim["inventory"] == inv), {})
                    # A saved explicit pre-start error is stronger than an unfinished queued row.
                    not_run = (not ran and claim.get("state") == "error" and
                               claim.get("description", "").startswith("not run:"))
                    self._status(job.sha, job.action, inv,
                                 "error" if not_run else state,
                                 claim["description"] if not_run else description)

    def queue_late_status(self, row, marker):
        """Retain verified evidence before releasing its block, until host publication succeeds."""
        if row.get("pr") and row.get("job"):
            self.state.safety_put("late_status", row["run_id"], {"row": row, "marker": marker})

    def _recover_late_statuses(self):
        for pending in self.state.safety_rows("late_status"):
            row, marker = pending["row"], pending["marker"]
            if any(block["run_id"] == row["run_id"] for block in self.state.blocks()):
                continue
            released = [entry for entry in self.state.block_audit()
                        if entry["run_id"] == row["run_id"] and entry.get("code") == row.get("code")]
            if not released:
                # Absence is not evidence of a human release; keep the obligation.
                continue
            if not any(entry.get("who") == "ferry" for entry in released):
                # A human release does not assert a clean execution or make the status green.
                self.state.safety_drop("late_status", row["run_id"])
                continue
            current = self._current
            try:
                notes = self._own_notes(row["pr"])
                if notes is None:
                    continue
                job = Job("apply", row["pr"], row["sha"], marker.get("user") or "ferry",
                          inventory=row["inventory"], id=row["job"], opened=row.get("started") or 0)
                self._find_page(job)
                self._current = job
                self._recover_statuses(job, marker, notes)
                self.state.safety_drop("late_status", row["run_id"])
            except Exception:
                log.warning("couldn't restore late-result status for job %s; retrying", row["job"], exc_info=True)
            finally:
                self._current = current

    def _restore_result_statuses(self, job: Job, m: dict, notes: list[Note]) -> None:
        """The commit statuses a posted result stands for, unless something newer was said since."""
        if not self.settings.commit_status or job.action not in COMMANDS:
            return
        if m.get("playbook"):
            # One project's result, also a late one that doesn't list its siblings: only the gate of all
            # affected projects may turn the inventory green.
            self._recover_project_statuses(job, m, notes)
            return
        inv, sha = m["inventory"], m["sha"]
        if job.action == "apply":
            out = Outcome(bool(m.get("ok")) and m.get("unsaved") is None, "apply", run=RunResult(0), extra=m)
            with self._intake_lock(self._enqueue_mutex):
                if not self._newer(job, m, inv, notes):
                    self._apply_status(sha, inv, out, m.get("user") or job.user)
            for name in m.get("not_run") or []:
                with self._intake_lock(self._enqueue_mutex):
                    if not self._newer(job, m, name, notes):
                        self._status(sha, "apply", name, "canceled",
                                     f"not run: `{m['stopped_by']}` {self._stopped_why(m)}")
            return
        rules = None
        if unchanged(m):  # apply.auto_pass_unchanged may pass it, under the ferry.yaml it was planned with
            cfg = self._default_config()
            if cfg is not None and cfg.digest() == m.get("config") and inv in [i.name for i in cfg.inventories]:
                rules = cfg.apply_for(inv)
        with self._intake_lock(self._enqueue_mutex):
            if not self._newer(job, m, inv, notes):
                self._plan_status(sha, inv, Outcome(bool(m.get("clean")), "plan", run=RunResult(0), extra=m), rules,
                                  job.pr)

    def _newer(self, job: Job, m: dict, inv: str, notes: list[Note]) -> bool:
        """Whether something newer than job's result `m` is known of `inv`: a signed comment, a later job in the
        history (a refusal is signed by nothing), or one that waits or runs now. Call it, and write, under
        _enqueue_mutex: then no newer job can come in between and be written over."""
        if any(claim["job"] > job.id and claim["pr"] == job.pr and claim["inventory"] == inv
               and (claim["sha"].startswith(job.sha) or job.sha.startswith(claim["sha"]))
               for claim in self.state.safety_rows("status_claim")):
            return True
        for note in notes:
            kind, other = render.trusted_marker(note.body, self.marker_key()) or (None, {})
            if kind in ("plan", "apply", "unlock") and other.get("inventory") == inv and other.get("at", 0) > m["at"]:
                return True
        if any(j.pr == job.pr and j.action in COMMANDS and j.inventory in (None, inv) for j in self._pending.values()):
            return True
        # A later queued job already owns its pending status, even if it never ran.
        return any(r["id"] > job.id and r["pr"] == job.pr and r["action"] in COMMANDS
                   and r["inventory"] in (None, inv)
                   for r in self.state.jobs(self.state.job_history) + self.state.unfinished_jobs())

    @staticmethod
    def _stopped_why(m: dict) -> str:
        if m["stopped_by"] != m["inventory"]:
            return "was refused"
        return UNSAVED if m.get("ok") else "didn't apply cleanly"

    def _say_not_run(self, job: Job, done: list[tuple[Note, dict]], notes: list[Note]) -> None:
        """An apply that stopped before some inventories says so in a comment after its last result."""
        for note, m in done:
            names = m.get("not_run")
            if not names:
                continue
            after = [n.body.splitlines()[:1] for n in notes[notes.index(note) + 1:]]
            if self._not_run_body(names, m["stopped_by"], self._stopped_why(m)).splitlines()[:1] in after:
                continue
            with self._intake_lock(self._enqueue_mutex):
                names = [name for name in names if not self._newer(job, m, name, notes)]
                body = self._not_run_body(names, m["stopped_by"], self._stopped_why(m))
                if names and body.splitlines()[:1] not in after:
                    self.vcs.post_note(job.pr, body)

    def _say_once(self, pr: int, body: str, notes: list[Note]) -> None:
        """A new comment, unless an earlier try at closing the same job already posted it."""
        if not any(n.body.strip() == body.strip() for n in notes):
            self.vcs.post_note(pr, body)

    def _say_untracked(self, job: Job, markers: list[dict], notes: list[Note]) -> None:
        """Up to 0.18.2 an apply noted its deferred hosts for catch-up after posting: that may be lost."""
        for m in markers:
            deferred = m.get("deferred") if isinstance(m.get("deferred"), dict) else {}
            hosts = sorted({*(m.get("skipped_deferred") or []), *deferred})
            if "job" in m or not hosts:
                continue
            inv = m["inventory"]
            known = {r["host"] for r in self.state.defer_rows(inv) if r.get("pr") == job.pr}
            lost = [h for h in hosts if h not in known]
            if lost:
                red = Redactor(values=list(self.startup_secret_values))
                names = ", ".join(render.inline(red.text(h)) for h in lost[:20])
                self._say_once(job.pr, (
                    f"⏳ **ferry catch-up** (`{inv}`): ferry restarted before it noted {len(lost)} deferred "
                    f"host(s): {names}. They won't be caught up after the merge: once they're free, plan and "
                    "apply them again."), notes)

    def _say_stopped(self, job: Job, shows: str | None, notes: list[Note], note: str) -> None:
        """On the job's ack while it still is one, else in a new comment. Then on its page: that never says
        that a job stopped before the change heard it (#198)."""
        if not job.pr:
            return
        body = self._ack_body(job, "stopped", note)
        if shows in ("queued", "running") and self._edit_ack(job, body):
            return self._page(job, "restarted", note)
        try:
            self._say_once(job.pr, body, notes)
        except Exception as e:
            log.warning("couldn't tell #%s that job %s stopped (%s)", job.pr, job.id, type(e).__name__)
            if not 400 <= (getattr(e, "status", None) or 0) < 500 or e.status in (408, 429):
                raise  # not an answer to this comment: the row stays open, and it is said later
        self._page(job, "restarted", note)

    def active_jobs(self) -> list[dict] | None:
        """Snapshot the worker and queue, not the bounded history. Never wait on a forge call."""
        if self.standby or not self._enqueue_mutex.acquire(blocking=False):
            return None
        try:
            return [{"id": j.id or None, "action": j.action,
                     "state": "queued" if j.running_at is None else "running",
                     "since": j.queued_at if j.running_at is None else j.running_at}
                    for j in self._pending.values()]
        finally:
            self._enqueue_mutex.release()

    def tell_waiting(self) -> None:
        """On a stop (#175): the jobs in the queue won't run, and whoever waits for one hears it now, not
        after the running job and the restart. What this doesn't get to, or can't say, recover_acks() says
        later: only the row of a job whose ack took the news is closed. An unlock after a close has none, so
        its row stays open and the next start runs it (#196)."""
        with self._intake_lock(self._enqueue_mutex):  # after it, the worker takes no new job
            waiting = [j for j in self._pending.values() if j is not self._active]
        for job in waiting:
            acked = bool(job.ack)
            why = ("ferry is stopping (an update or a restart). Nothing ran: comment "
                   f"`/ferry {job.action}` again in a few minutes.")
            told = self._edit_ack(job, self._ack_body(job, "stopped", why))
            if told:
                self._page(job, "end", "stopped", why)
            else:
                self._page(job, "hold", "⚠️ Stopped", "ferry is stopping, so this job won't run. The change couldn't "
                                                      "be told yet: ferry does that when it is back.")
            for inv in ([job.inventory] if job.inventory else self._inventories):
                if acked and job.action in COMMANDS and inv in self._inventories:
                    self._post_status(job.sha, job.action, inv, "canceled", "ferry stopped before this ran", job)
            with self._intake_lock(self._enqueue_mutex):
                self._pending.pop(job.seq, None)
            if job.id and told:
                try:
                    self.state.update_job(job.id, {"result": "error", "cause": "restarted"})
                except Exception:
                    log.exception("couldn't close job %s", job.id)

    def _say_waiting(self, number: int, sha: str, author: str, who: str = "authors") -> None:
        marker = f"{WAITING_MARKER} {sha} -->"
        if any(marker in n.body for n in self.vcs.list_notes(number) if n.author == self.vcs.bot_username()):
            return
        self.vcs.post_note(number, (
            f"ferry doesn't plan automatically for {who} without {self.access} (@{author}): a plan runs "
            f"this {self.noun}'s playbooks against the hosts. Someone with {self.access} can comment "
            f"`/ferry plan` after reading it (`/ferry plan --sha {sha[:12]}` pins this commit).\n\n{marker}"))

    # ---- worker (slow path: one job at a time) --------------------------------------------------

    def run_job(self, job: Job) -> dict:
        """One job, as one trace (#134): `ferry.job`, from the webhook's arrival when there was one."""
        started_ns = tracing.now_ns()
        attrs = {"ferry.action": job.action, "ferry.repo": self.settings.repo, "ferry.vcs": self.vcs_kind,
                 "ferry.change": job.pr or None, "ferry.sha": job.sha or None, "ferry.inventory": job.inventory,
                 "ferry.trigger": "schedule" if job.action in SCHEDULED else "webhook",
                 "ferry.pinned": job.pinned, "ferry.limit_set": job.limit is not None}
        with tracing.span("ferry.job", attrs, start_ns=job.received_ns or job.queued_ns or None) as root:
            if job.received_ns and job.queued_ns:
                tracing.timed("ferry.intake", job.received_ns, job.queued_ns)
            if job.queued_ns:
                tracing.timed("ferry.queue_wait", job.queued_ns, started_ns)
            try:
                with self._intake_lock(self._enqueue_mutex):
                    job.running_at = self.clock()
                self._page(job, "queue", 0, 0)
                self._tell_queue()
                result = self._run_job(job)
            finally:
                with self._intake_lock(self._enqueue_mutex):
                    self._pending.pop(job.seq, None)
                self._active = None
                persistence = getattr(self.state, "persistence", None)
                if persistence:
                    persistence.local.finished = False
                    persistence.local.waiting = None  # the notice was for this job's change
                self._current = None
                self._tell_queue()
            root.set_attributes({"ferry.result": result.get("result"), "ferry.seconds": result.get("seconds")})
            if result.get("result") == "error":
                root.error("job error")
        if job.shares:
            try:
                self._requeue_shares(job, result)
            except Exception:  # never stops the worker
                log.exception("couldn't queue the requests that shared a plan of #%s", job.pr)
        return result

    vcs_kind = "github"

    def _do_job(self, job: Job, result: dict) -> None:
        """What the job is for. However it leaves, the thread only says from then on how the job ended."""
        try:
            if self._acked(job):
                with tracing.span("ferry.ack", {"ferry.ack.state": "running"}):
                    self._start_ack(job)
            off = self._disabled(job.action, fresh=job.action == "apply") if job.action in COMMANDS else None
            if job.action == "plan" and not job.pinned and not self.switches()["autoplan"]:
                result.update(error="autoplan disabled", skipped=True)  # switched off while queued
            elif off:  # switched off while the job waited in the queue: nothing runs
                result.update(inventories={"*": {"ok": False, "reasons": [off]}})
                if job.pr:
                    self._report_not_run(job, f"{off}. Nothing ran against the hosts.")
            elif job.action == "unlock":
                result.update(self._unlock_command(job) if job.pinned else self._unlock(job))
            elif job.action == "drift":
                result.update(self._drift())
            elif job.action == "catchup":
                result.update(self._catchup(job))
            else:
                result.update(self._plan_or_apply(job))
        finally:
            persistence = getattr(self.state, "persistence", None)
            if persistence:
                persistence.finishing()

    def _run_job(self, job: Job) -> dict:
        try:
            if self.runs:
                self.runs.expire()
            self.recover_drift()
        except Exception:  # what they would have freed stays locked; the worker must live to say so (#197)
            log.exception("couldn't clean up old leases and drift locks before job %s", job.id or job.action)
        started = self.clock()
        result = {"job": job.action, "pr": job.pr, "sha": job.sha[:12], "ok": False}
        self._job_red = None
        self._running, self._settled = {}, set()
        self._current = job
        try:
            self._do_job(job, result)
        except Fenced:
            # The dispatch result is archived separately. Never edit an ack or write state.
            return {**result, "error": "S3 ownership lost", "result": "error", "fenced": True}
        except (RunNotStarted, Away) as e:
            result["cause"] = why_mod.cause_of(e)
            # Away only comes from a save before Ansible started: later ones wait (Persistence.finishing).
            red = self._job_red or Redactor(values=list(self.startup_secret_values))
            result["error"] = "ferry couldn't save its state" if isinstance(e, Away) else red.text(str(e))
            log.error("job %s (%s for #%s): Ansible not started: %s", job.id, job.action, job.pr, result["error"])
            if job.action in COMMANDS:
                for inv in ([job.inventory] if job.inventory else self._inventories):
                    key = (job.sha, job.action, inv)
                    if inv in self._inventories and (key in self._running or key not in self._settled):
                        self._status(job.sha, job.action, inv, "error", f"not run: {result['error']}"[:140])
            if job.pr and job.action in ("plan", "apply"):
                self._report_not_run(job, f"{result['error']}. Ansible wasn't started. If this job has results in "
                                          f"earlier comments, they stand. Comment `/ferry {job.action}` again when "
                                          "that is mended.")
        except CheckoutError as e:
            result.update(error=str(e), skipped=True)
            log.warning("job %s for #%s skipped: %s", job.action, job.pr, e)
            if job.pinned:  # someone asked for this commit: tell them it didn't run
                self._report_moved(job, str(e))
        except HeadMoved as e:
            result.update(error=str(e), skipped=True)
            self._report_moved(job, str(e))
        except NotOpen as e:
            result.update(error=str(e), skipped=True)
            if job.pinned:
                self._report_not_run(job, f"{e}. Nothing ran against the hosts.")
        except OldRun as e:  # its row stays open, and _run_left() tries again
            result.update(error=str(e), cause=why_mod.cause_of(e))
            log.info("the unlock of closed #%s waits: %s", job.pr, e)
        except NotSaved as e:
            result.update(error=str(e), cause=why_mod.cause_of(e))
            log.error("job %s (%s for #%s) not started: %s", job.id, job.action, job.pr, e)
            for inv in ([job.inventory] if job.inventory else self._inventories):
                if inv in self._inventories:
                    self._status(job.sha, job.action, inv, "error", "not run: ferry couldn't save its state")
            self._report_not_run(job, (
                f"{e}, so it didn't start this {job.action}: after a restart it couldn't have told that it had. "
                "Nothing ran against the hosts. The service log has the reason (a full disk, for example). Once "
                f"that is mended, comment `/ferry {job.action}` again."))
        except NotHandled as e:
            result.update(error=str(e), skipped=True)
            log.info("job %s for #%s not run: %s", job.action, job.pr, e)
            if job.pinned:
                self._report_not_run(job, f"{e}. Nothing ran against the hosts.")
        except Exception as e:  # report on the PR, keep the service up
            red = self._job_red or Redactor(values=list(self.startup_secret_values))
            result.update(error=red.text(f"{type(e).__name__}: {e}"), cause=why_mod.cause_of(e))
            log.error("job %s for #%s failed: %s", job.action, job.pr, result["error"])
            for (sha, kind, inv) in list(self._running):
                self._status(sha, kind, inv, "error", f"ferry couldn't finish the {kind}")
            if job.pr and job.action in ("plan", "apply"):
                self._report_error(job, result["error"])
        # Statuses this job set to running that nothing resolved (it stopped before that inventory).
        for (sha, kind, inv) in list(self._running):
            if kind == "apply":  # terminal: GitLab won't take running -> pending (#117)
                self._status(sha, kind, inv, "canceled", "not applied")
            else:
                self._status(sha, kind, inv, "failure", "not run")
        finished = self.clock()
        result["seconds"] = round(finished - started, 1)
        result["result"] = job_result(result)
        result["cause"] = why_mod.of_job(result)
        try:
            with tracing.span("ferry.ack", {"ferry.ack.state": "done"}):
                self._close_ack(job, result)
        except Exception:  # an ack never fails a job
            log.exception("couldn't close the ack of job %s for #%s", job.action, job.pr)
        try:
            self._end_page(job, result)
        except Exception:  # nor does its page
            log.exception("couldn't close the page of job %s for #%s", job.action, job.pr)
        self.last_job = result
        log.info("job done: %s", result)
        try:
            self.metrics.job_done(job.action, result["result"], finished - started, finished,
                                  trigger="schedule" if job.action in SCHEDULED else "webhook")
            row = {"action": job.action, "pr": job.pr or None, "sha": job.sha[:12] or None,
                   "user": job.user or None, "inventory": job.inventory, "limit": job.limit,
                   "tags": job.tags, "skip_tags": job.skip_tags, "playbook": job.playbook,
                   "extra_vars": job.extra_vars, "extra_vars_names": job.extra_vars_names,
                   "result": result["result"], "cause": result["cause"], "started": started, "seconds": result["seconds"],
                   "trigger": "schedule" if job.action in SCHEDULED else "webhook",
                   "trace_id": tracing.trace_id()}
            if job.action == "unlock" and not job.pinned and result["result"] == "error":
                # The locks couldn't be written, and no other event comes for them. The row stays open: this
                # run tries again, or else the next one (#196).
                self._left.append(job)
            elif job.id:  # opened when it was queued (#89)
                self._unclosed[job.id] = {**row, "ack": job.ack or None}
                self._close_rows()
            else:
                self.state.record_job(row)
        except Exception:  # bookkeeping never fails a job
            log.exception("couldn't record job %s for #%s", job.action, job.pr)
        return result

    def _close_rows(self) -> None:
        """Save how jobs ended, also those whose save failed earlier: left open, a restart much later would tell
        their changes that it had interrupted them."""
        self._reclose_at = self.clock() + self.REREAD_SECONDS
        for job_id, row in list(self._unclosed.items()):
            try:
                self.state.update_job(job_id, row)
            except LookupError:
                log.warning("job %s has no row any more: it isn't in the history", job_id)
            del self._unclosed[job_id]

    def _unlock(self, job: Job) -> dict:
        """Release the PR's locks straight from the lock table: no git, no ferry.yaml, so an
        unreachable code host can't leak a lock (#14). A PR that was reopened in the meantime keeps
        its locks; if its state can't be read, the (fresh, verified) close event is trusted. One kept over
        a restart brings the state along (_run_left). Neither frees a lock while a run from before a restart may
        still be going. Without an executor only a restored one keeps it: a fresh close would never free any."""
        if self.settings.executor_socket and not self._old_runs_over():
            raise OldRun("a run from before the restart may still be going")
        try:
            if self.vcs.get_change_request(job.pr).open if job.still_open is None else job.still_open:
                return {"ok": True, "released": [], "skipped": f"{self.noun} is open again"}
        except Exception as e:
            log.warning("#%s: couldn't read its state (%s); releasing its locks anyway", job.pr, e)
        held = self.locks.held(job.pr) if job.restored and not self._old_runs_over() else []
        if held:
            why = "without an executor ferry can't tell whether a run from before the restart is still going"
            log.warning("#%s is closed, but keeps its lock on %s: %s. Make sure that no ansible-playbook of it runs, "
                        "then comment `/ferry unlock` on it", job.pr, ", ".join(held), why)
            return {"ok": True, "released": [], "skipped": True, "error": why}
        return {"ok": True, "released": self.locks.release_all(job.pr)}

    def _unlock_command(self, job: Job) -> dict:
        """`/ferry unlock [inventory]` (#30): release the locks this PR holds and say so with a signed
        marker, after which its plan no longer applies (apply re-takes the lock, so it must re-plan)."""
        if self.settings.executor_socket and not self._old_runs_over():
            why = Why("earlier_run", "ferry was restarted, and a plan or apply from before may still be running for "
                      f"this {self.noun}")
            self._post_result(job, job.pr, f"`/ferry unlock`: nothing changed. {why[0].upper() + why[1:]}. Comment "
                                           "again in a few minutes.")
            return {"ok": False, "inventories": {job.inventory or "*": {"ok": False, "reasons": [why]}}}
        if job.inventory:
            released = [job.inventory] if self.locks.release(job.inventory, job.pr) else []
        else:
            released = sorted(self.locks.release_all(job.pr))
        if not released:
            what = f"the lock on `{job.inventory}`" if job.inventory else "any inventory lock"
            self._post_result(job, job.pr, f"`/ferry unlock`: this {self.noun} doesn't hold {what}. Nothing changed.")
            none = Why("nothing_to_unlock", "no lock held")
            return {"ok": False, "inventories": {job.inventory or "*": {"ok": False, "reasons": [none]}}}
        for inv in released:
            stamp = {"job": job.id, **({"end": "ok"} if inv == released[-1] else {})} if job.id else None
            self._post_result(job, job.pr, render.unlock_comment(inv, job.user, self.clock(), self.marker_key(), stamp))
        log.info("#%s: %s released %s with /ferry unlock", job.pr, job.user, ", ".join(released))
        return {"ok": True, "released": released}

    def _redactor(self, cfg, env: dict) -> Redactor:
        # The job's own credentials (OpenBao token, ...) live only in the per-job env, not os.environ:
        # redact their values too, in comments and in the echoed log. The vault password lives in a
        # file: its contents are masked as well (#24).
        values = list(self.startup_secret_values)
        pw_file = env.get("ANSIBLE_VAULT_PASSWORD_FILE")
        if pw_file:
            try:
                raw = Path(pw_file).read_text()
                values += [raw, raw.strip()]
            except OSError:
                log.warning("couldn't read the vault password file to redact it")
        red = Redactor(cfg.redact.patterns, cfg.redact.env_vars, cfg.redact.sensitive_paths,
                       environ={**os.environ, **env}, values=values)
        self._job_red = red  # the newest one has the most to mask: the error report uses it
        return red

    def _runner(self, cfg, checkout: Path, env: dict, red: Redactor):
        runner = self.runner_factory(checkout, cfg.guard.busy_marker, {**env, "FERRY_DEFER_FACT": cfg.guard.defer_fact})
        if isinstance(runner, AnsibleRunner):
            runner.echo = red.text
            if self.settings.job_timeout_minutes > 0:
                runner.timeout = self.settings.job_timeout_minutes * 60
        return runner

    def _engine(self, cfg, checkout: Path, env: dict, job: Job | None = None, stamp=None) -> Engine:
        red = self._redactor(cfg, env)
        vcs = _JobVCS(self, job) if job is not None else self.vcs
        return Engine(cfg, checkout, self._runner(cfg, checkout, env, red), vcs, self.locks, red,
                      clock=self.clock, config_from_default_branch=True, apply_how="comment `/ferry apply` once the PR is approved",
                      default_branch=self.settings.default_branch, marker_key=self.marker_key(),
                      pushers=self.state.pushers, audit=self.audit,
                      live=JobLive(self, job) if self.live is not None else None, stamp=stamp,
                      apply_guard=self.inventory_blocks.refusal,
                      plan_guard=self.inventory_blocks.plan_refusal,
                      plan_observer=self.inventory_blocks.planned,
                      apply_context=lambda *args, **meta: self._execution(*args, job=job, env=env, **meta),
                      start_guard=self._start_guard,
                      finish_guard=lambda req, run, execution: self._finish_guard(req, run, execution, job=job))

    def _start_guard(self, request, execution=None):
        persistence = getattr(self.state, "persistence", None)
        if persistence:
            from .s3state import Fenced
            try:
                persistence.start(request, execution, refusal=lambda: self._disabled('apply', fresh=True))
            except Fenced as error:
                persistence.failure = error
                raise
            except RunNotStarted:
                # An apply's running row is taken back even if the store is away; the next confirmed save says so.
                # A plan or a drift run has none, and nothing would end the leniency after it.
                if execution:
                    persistence.local.refused_start = True
                raise

    def _finish_guard(self, request, run, execution=None, *, job=None):
        persistence = getattr(self.state, "persistence", None)
        if not persistence:
            return
        if request.check:
            # Plans/drift can be repeated; no permanent apply evidence or result row is needed.
            persistence.local.finished = True
            persistence.retry(persistence.persist)
            return
        import uuid
        row = next((r for r in self.state.safety_rows("running")
                    if execution and r["run_id"] == execution["run_id"]), None)
        row = dict(row or dict(run_id="dispatch-" + uuid.uuid4().hex,
                              job=job.id if job else None, pr=job.pr if job else None,
                              inventory=job.inventory if job else None, sha=job.sha if job else ""))
        row.update(ok=run.clean, killed_at_limit=run.timed_out, ended=run.ended_by_itself, finished=self.clock(), at=self.clock(),
                   rc=run.rc, counts=run.counts(), deferred=run.deferred,
                   user=job.user if job else "ferry")  # a successor's status says who applied
        row["marker"] = render.marker("plan" if request.check else "apply", row, self.marker_key())
        notified = False
        def waiting():
            nonlocal notified
            if notified:
                return
            notified = True
            if row.get("pr"):
                try:
                    self.vcs.post_note(row["pr"], "Ansible has finished, but ferry cannot save its result yet. "
                                       "The result will follow after storage is available.")
                except Exception:
                    log.warning("couldn't post the pending-storage notice")
        def complete_state():
            # InventoryBlocks owns the single ending transaction for every runner exit.
            if execution and execution.get("record_result"):
                execution["record_result"](run)
            else:
                with persistence.mutation():
                    self.state.safety_put("result", row["run_id"], row)
                    self.state.safety_drop("running", row["run_id"])
        try:
            persistence.finish(row, run, waiting=waiting, before_state=complete_state)
        except Fenced:
            if self.audit is not None and execution and execution.get("audit_id"):
                # Rendering here is append-only: the normal engine path must not mutate
                # restored pages/indexes after its immutable dispatch result was fenced.
                from . import audit as audit_mod
                red = self._job_red or Redactor(values=list(self.startup_secret_values))
                record = audit_mod.build_record(
                    run_id=execution["audit_id"], action="apply", repo=self.settings.repo,
                    change=row.get("pr"), sha=row.get("sha", ""), inventory=row.get("inventory", ""),
                    user=job.user if job else "ferry", at=row["at"], run=run, red=red,
                    result={"clean": run.clean, "ended": run.ended_by_itself,
                            "killed_at_limit": run.timed_out, "counts": run.counts(),
                            "verdict": "clean" if run.clean else "failed"},
                    rollup="Late result from an owner that lost ownership; see full task results and output.")
                record["execution"] = {k: row.get(k) for k in ("run_id", "job", "inventory", "sha")}
                record["deferred"] = run.deferred
                if "extra_vars" in row:
                    record["extra_vars"] = red.text(variables.typed(row["extra_vars"]))
                persistence.retry(lambda: self.audit.store.deliver(record), waiting=waiting)
            # Append only: a successor may now own every old ack and status.
            if row.get("pr"):
                try:
                    self.vcs.post_note(row["pr"], "ferry lost ownership while this run was in progress. "
                        f"Its late result is saved as `runs/{row['run_id']}` (clean: {run.clean}). "
                        "The successor controls the inventory block.\n\n" + row["marker"])
                except Exception:
                    log.warning("late result saved; code host could not be told")
            raise

    @contextmanager
    def _execution(self, *args, env, **meta):
        persistence = getattr(self.state, "persistence", None)
        end = self._certificate_end(env)
        if persistence:
            persistence.local.finished = False  # before this start a save that fails refuses it
            off = self._disabled('apply', fresh=True)
            if off:
                raise RunNotStarted(off)
            persistence.require_ready()
            if self.bao is not None and (end is None or end < self.clock() + self.settings.job_timeout_minutes * 60):
                raise RunNotStarted(Why("credentials_failed", "SSH certificate does not cover the job limit"))
        try:
            with self.inventory_blocks.execution(*args, certificate_expires_at=end, **meta) as execution:
                if persistence:
                    # execution() has saved the running row, run id, limit and certificate end.
                    execution["receipt"] = persistence.receipt
                yield execution
        finally:
            if persistence:
                persistence.local.refused_start = False

    @staticmethod
    def _certificate_end(env):
        value = env.get("FERRY_CERTIFICATE_EXPIRES_AT")
        return int(value) if value is not None else None

    def _report_moved(self, job: Job, why: str) -> None:
        self._report_not_run(job, f"{why}. Nothing ran against the hosts. Read the new commits, then "
                                  f"comment `/ferry {job.action}` again.")

    def _report_not_run(self, job: Job, text: str) -> None:
        self._page_reason(job, text)
        try:
            self._post_result(job, job.pr, f"### ferry {job.action}: not run\n\n{text}")
        except Exception:
            log.exception("couldn't report on #%s", job.pr)

    def _plan_or_apply(self, job: Job) -> dict:
        if job.action == "plan" and not job.pinned:
            job.extra_vars = None  # automatic plans never inherit extra variables
        if job.action != "plan" and job.extra_vars is not None:
            self._report_not_run(job, self._variables_apply_refusal(job.action))
            return {"ok": False, "reasons": [Why("bad_request", "apply takes no extra variables")]}
        bad_tags = self._tags_refusal(job.action, job.tags, job.skip_tags)
        if bad_tags:
            self._report_not_run(job, bad_tags)
            return {"ok": False, "reasons": [Why("bad_request", bad_tags)]}
        self._page(job, "step", "Reading the change")
        with tracing.span("ferry.change_lookup"):
            cr = self.vcs.get_change_request(job.pr)
        if not cr.open:  # closed while queued: no checkout, no credentials, no lock
            raise NotOpen(f"the {self.noun} is {cr.state}")
        if job.pinned:
            head = cr.head_sha
            if head != job.sha:
                raise HeadMoved(f"the {self.noun} head moved from `{job.sha[:12]}` to `{head[:12]}` "
                                f"after the `/ferry {job.action}` comment")
        self._page(job, "step", "Checking out the default branch")
        with tracing.span("ferry.checkout", {"ferry.checkout.ref": "default_branch"}):
            main_dir, _ = self.workspace.main(self.settings.default_branch)
        with because("config_invalid"):
            cfg = config_mod.load(main_dir / "ferry.yaml")  # from the default branch, never the PR
            host_env = host_key_env(known_hosts(cfg, main_dir)[0])
        self._redactor(cfg, {})  # the error report masks ferry.yaml's patterns from here on
        self._learn(cfg)
        # Only PRs into the default branch or ferry.yaml's base_branches (#22): checked before the PR
        # is checked out or any credential exists. The engine checks again against live state.
        why = Engine(cfg, main_dir, _NoRunner(), default_branch=self.settings.default_branch).base_reason(cr)
        if why:
            raise NotHandled(why.replace("MR", self.noun))
        # An automatic plan into a branch ferry didn't know it handles had no ack to start with (_acked). Now
        # it's known, and nothing goes on that isn't saved as running (#197).
        if not job.saved:
            self._start_ack(job)
        try:
            if job.playbook is not None:
                job.playbook = cfg.select_playbook(job.playbook)
        except ValueError as e:  # before the checkout, the lock and any credential
            self._report_not_run(job, f"`--playbook` {render.inline(job.playbook[:120])}: {e}.")
            return {"ok": False, "reasons": [Why("bad_request", str(e))]}
        if job.extra_vars is not None and not cfg.playbooks:
            self._report_not_run(job, variables.NAMED_PROJECT_REQUIRED)
            return {"ok": False, "reasons": [Why("bad_request", variables.NAMED_PROJECT_REQUIRED)]}
        if job.action == "plan" and job.limit is not None:
            for project in cfg.projects(job.inventory):
                selected = project.name == job.playbook if job.playbook is not None else project.autoplan
                if selected and project.scope == "all":
                    reason = Engine(cfg, main_dir, _NoRunner()).scope_all_limit_reason(project.name)
                    self._report_not_run(job, reason)
                    return {"ok": False, "reasons": [reason]}
        self._page(job, "inventories", [job.inventory] if job.inventory else [i.name for i in cfg.inventories])
        rebased = self._auto_rebase(cfg, cr, job)
        if rebased is not None:
            return rebased
        self._page(job, "step", "Checking out the change")
        with tracing.span("ferry.checkout", {"ferry.checkout.ref": "change"}):
            checkout = self.workspace.pull_request(job.pr, job.sha)
        try:
            if self.settings.galaxy != "skip" and (checkout / "requirements.yml").is_file():
                self._page(job, "step", "Installing the collections of requirements.yml")
            env = {**self._collections(checkout), **host_env}
            if cfg.playbooks:
                return self._projects_plan_or_apply(job, cfg, checkout, env)
            invs = [job.inventory] if job.inventory else [i.name for i in cfg.inventories]
            outcomes: dict = {}
            resolved: dict = {}
            selections: dict = {}
            planned: dict = {}
            fresh_locks: set = set()
            unsaved: set = set()  # inventories whose apply ran, but not all it leaves for later was saved
            culprit, why = None, ""

            def ended(inv: str, ok: bool) -> dict:
                return {"ok": ok, **({"unsaved": True} if inv in unsaved else {})}

            def stamp(inv: str, ok: bool) -> dict:
                """What this job's results say of it (#194): its number, and on the last one how it ended."""
                if not job.id:
                    return {}
                failed = job.action == "apply" and not ok
                if inv != todo[-1] and not failed:
                    return {"job": job.id}
                rest = [i for i in invs if i not in outcomes and i != inv]
                ends = {**outcomes, inv: ended(inv, ok), **{i: {"ok": False, "reasons": ["not run"]} for i in rest}}
                end = job_result({"ok": all(o["ok"] for o in ends.values()), "inventories": ends})
                return {"job": job.id, "end": end,
                        **({"not_run": rest, "stopped_by": inv if failed else culprit} if rest else {})}

            def ran(inv: str):
                def track(out) -> list[str] | None:
                    hosts = self._track_deferred(job, inv, out, planned[inv], checkout)
                    if hosts is not None:
                        unsaved.add(inv)
                    return hosts
                return track

            if job.action == "apply":
                # Every apply gate first, without credentials: a refused apply (no approval, a stale
                # plan) costs no OpenBao login and no certificate. apply() checks again with them.
                pre = Engine(cfg, checkout, _NoRunner(), _JobVCS(self, job), self.locks, self._redactor(cfg, env),
                             clock=self.clock, default_branch=self.settings.default_branch,
                             marker_key=self.marker_key(), pushers=self.state.pushers,
                             config_from_default_branch=True, apply_guard=self.inventory_blocks.refusal,
                             plan_guard=self.inventory_blocks.plan_refusal)
                bare = pre.bare_apply_reason(job.inventory)
                if bare:  # apply.require_inventory (#27): nothing runs, not even the first one
                    out = pre.apply_precheck(job.pr, job.sha, job.user, None)
                    for inv in invs:
                        self._refused_status(job.sha, inv, out.reasons)
                    return {"ok": False, "inventories": {"*": {"ok": False, "reasons": out.reasons}}}
                for inv in invs:
                    plan = pre.latest_plan(job.pr, inv)
                    auto = cfg.apply_for(inv).auto_pass_unchanged
                    if not job.inventory and nothing_to_apply(plan, job.sha, cfg.digest(), auto):
                        # #117: a bare apply skips what has nothing to apply; named, it's checked as ever
                        if matched_no_hosts(plan):
                            outcomes[inv] = {"ok": True, "reasons": ["nothing to apply: its plan matched no hosts"]}
                            self._settle(job, inv, True, outcomes[inv]["reasons"])
                            self._status(job.sha, "apply", inv, "success", "nothing to apply")
                        else:  # apply.auto_pass_unchanged
                            outcomes[inv] = {"ok": True, "reasons": ["nothing to apply: its plan changed nothing"]}
                            self._settle(job, inv, True, outcomes[inv]["reasons"])
                            self._status(job.sha, "apply", inv, "success", AUTO_PASS)
                        continue
                    self._page(job, "step", f"Checking whether {inv} may be applied")
                    with tracing.span("ferry.apply_checks", {"ferry.inventory": inv}):
                        out = pre.apply_precheck(job.pr, job.sha, job.user, inv)
                    if out is None:
                        planned[inv] = plan
                        selections[inv] = {k: plan.get(k) for k in ("tags", "skip_tags", "playbook")}
                    if out is not None:
                        outcomes[inv] = {"ok": False, "reasons": out.reasons}
                        self._settle(job, inv, False, out.reasons)
                        self._refused_status(job.sha, inv, out.reasons)
                        culprit, why = inv, "was refused"
                        break  # in order: what comes after a refused inventory doesn't run (#27)
            todo = [i for i in (invs[: invs.index(culprit)] if culprit else invs) if i not in outcomes]
            if todo and job.action == "plan":
                # #84: policy is static and needs no lock and no credential. Refusing here, before the
                # pre-lock loop, leaves a free inventory free and does not take, release, or steal a
                # lock (this PR, another PR, or a holder the code host no longer has). Credentials are
                # not fetched either. The comment and plan status match a refusal from plan().
                probe = Engine(cfg, checkout, _NoRunner(), clock=self.clock,
                               config_from_default_branch=True)
                violations = probe.policy_check()
                if violations:
                    reasons = [Why("policy", "policy check failed:")] + violations
                    eng = self._engine(cfg, checkout, env, job)
                    for inv in todo:
                        out = eng._refuse("plan", job.pr, inv, job.sha, reasons)
                        self._settle(job, inv, False, out.reasons)
                        self._plan_status(job.sha, inv, out, cfg.apply_for(inv), job.pr)
                        outcomes[inv] = {"ok": False, "reasons": out.reasons}
                    return {"ok": False, "inventories": {inv: outcomes[inv] for inv in invs}}
                # Plans also must acquire before credentials: a CLI holder is never a PR to query.
                # Only where the plan reaches a host (#123): a no-host plan takes no lock and waits
                # on nobody's. Telling may resolve play patterns (#120), which needs no credential.
                pre = Engine(cfg, checkout, _NoRunner(), self.vcs, self.locks, clock=self.clock,
                             config_from_default_branch=True)
                with tracing.span("ferry.changed_files"):
                    files = self.vcs.changed_files(job.pr)
                for inv in todo:
                    self._page(job, "step", f"Working out the hosts of {inv} and taking its lock")
                    with tracing.span("ferry.reach", {"ferry.inventory": inv}) as reach_span:
                        if pre.scope_for(files, inv, job.playbook).narrow and isinstance(pre.runner, _NoRunner):
                            pre.runner = self._runner(cfg, checkout, env, self._redactor(cfg, env))  # no credentials
                        reaches, resolved[inv] = pre.reaches_hosts(job.pr, inv, files, job.playbook)
                        reach_span.set_attribute("ferry.reach.hosts", bool(reaches))
                    if not reaches:
                        continue
                    prior = self.locks.get(inv)
                    if prior is None or prior.holder != job.pr:
                        fresh_locks.add(inv)  # taken by this plan: released again if the plan is refused
                    reason = pre._lock_conflict(inv, job.pr, job.sha, job.user)
                    if reason:
                        self._report_not_run(job, reason)
                        return {"ok": False, "inventories": {inv: {"ok": False, "reasons": [reason]}}}
            if todo:
                if job.action == "plan":
                    for inv in todo:
                        self._status(job.sha, "plan", inv, "running", "running")
                self._page(job, "step", "Getting the job's credentials")
                with job_credentials(self.bao, self.settings.ssh_user) as creds:
                    eng = self._engine(cfg, checkout, {**env, **creds}, job, stamp)
                    for inv in todo:
                        self._page(job, "step", f"Starting {inv}")
                        if job.action == "plan":
                            out = eng.plan(job.pr, job.sha, job.user, inv, limit=job.limit,
                                           tags=job.tags, skip_tags=job.skip_tags, resolved=resolved.get(inv),
                                           playbook=job.playbook)
                            if out.run is None and not out.ok and not out.extra and inv in fresh_locks:
                                # Refused before it ran (policy, limit, ...): there is no plan to apply,
                                # so the lock this plan took must not hold the inventory (#154 spike).
                                self.locks.release(inv, job.pr)
                            self._settle(job, inv, out.ok, out.reasons, out)
                            self._plan_status(job.sha, inv, out, cfg.apply_for(inv), job.pr)
                        else:
                            self._status(job.sha, "apply", inv, "running", "running")
                            out = eng.apply(job.pr, job.sha, job.user, inv, expected_plan=planned[inv],
                                            ran=ran(inv))
                            self._settle(job, inv, out.ok, out.reasons, out)
                            self._apply_status(job.sha, inv, out, job.user)
                        if out.extra:
                            selections[inv] = {k: out.extra.get(k) for k in ("tags", "skip_tags", "playbook")}
                        outcomes[inv] = {**ended(inv, out.ok), "reasons": out.reasons, "ran": out.run is not None,
                                         "cause": why_mod.of_outcome(out),
                                         **selections.get(inv, {})}
                        if job.action == "apply" and not out.ok:
                            culprit, why = inv, ("was refused" if out.run is None else
                                                 self._stopped_why({**out.extra, "stopped_by": inv}))
                            break  # a half-applied staging doesn't go on to production (#27)
            skipped = [inv for inv in invs if inv not in outcomes]
            for inv in skipped:
                outcomes[inv] = {"ok": False, "reasons": [f"not run: `{culprit}` {why}"]}
                self._page(job, "settle", inv, "notrun", [f"`{culprit}` {why}"])
                if job.action == "apply":
                    self._status(job.sha, "apply", inv, "canceled", f"not run: `{culprit}` {why}")
            if skipped:
                self._post_result(job, job.pr, self._not_run_body(skipped, culprit, why))
            if selections and all(s == next(iter(selections.values())) for s in selections.values()):
                selection = next(iter(selections.values()))
                job.tags, job.skip_tags = selection["tags"], selection["skip_tags"]
                job.playbook = selection["playbook"]
            return {"ok": all(o["ok"] for o in outcomes.values()),
                    "inventories": {inv: outcomes[inv] for inv in invs}}
        finally:
            self.workspace.discard(checkout)

    def _projects_plan_or_apply(self, job: Job, cfg, checkout: Path, env: dict) -> dict:
        """Named playbooks share inventory locks but never plan records or completion state."""
        invs = [job.inventory] if job.inventory else [i.name for i in cfg.inventories]
        pre = Engine(cfg, checkout, _NoRunner(), _JobVCS(self, job), self.locks,
                     self._redactor(cfg, env), clock=self.clock,
                     default_branch=self.settings.default_branch, marker_key=self.marker_key(),
                     pushers=self.state.pushers, config_from_default_branch=True)
        pairs = []
        outcomes = {}
        page_outcomes = {}
        plans = {}
        resolved = {}
        failed_inventories = set()
        files = self.vcs.changed_files(job.pr)
        try:
            for inv in invs:
                # A named project bound to another inventory is omitted from a bare inventory loop.
                if job.playbook is not None and job.inventory is None:
                    if job.playbook not in [p.name for p in cfg.projects(inv)]:
                        continue
                if job.action == "plan":
                    for notice in pre.project_notices(job.pr, inv, files):
                        self._post_result(job, job.pr, pre.red.text(notice))
                targets = pre.project_targets(job.pr, inv, job.playbook, autoplan=job.action == "plan", files=files)
                if job.action == "apply" and job.playbook is None:
                    affected = targets
                    targets = pre.project_apply_targets(job.pr, job.sha, inv, files=files)
                    omitted = [name for name in affected if name not in targets]
                    if omitted:
                        commands = ", ".join(f"`/ferry plan {inv} -p {name}`" for name in omitted)
                        notice = ("### ferry: manual playbooks not applied\n\n"
                                  "No trusted current-HEAD plan; the apply gate stays closed: " + commands + ".")
                        self._post_result(job, job.pr, pre.red.text(notice))
                pairs.extend((inv, name) for name in targets)
                if job.action == "plan" and job.playbook is None:
                    omitted = set(pre.project_targets(job.pr, inv)) - set(targets)
                    if omitted:
                        commands = ", ".join(f"`/ferry plan {inv} -p {name}`" for name in sorted(omitted))
                        notice = ("### ferry: manual playbooks affected\n\n"
                                  "Not planned automatically; the apply gate stays closed: " + commands + ".")
                        self._post_result(job, job.pr, pre.red.text(notice))
            # Project YAML order is primary, including across inventory boundaries.
            order = {project.name: index for index, project in enumerate(cfg.projects())}
            pairs.sort(key=lambda pair: order[pair[1]])
            if job.extra_vars is not None:
                if not pairs:
                    raise ValueError("extra variables need a selected project: use `/ferry plan -p NAME`")
                for inv, name in pairs:
                    project = next(p for p in cfg.projects(inv) if p.name == name)
                    variables.validate(job.extra_vars, project.extra_vars)
                self._remember_variables(job, job.extra_vars)
            bare = pre.bare_apply_reason(job.inventory) if job.action == "apply" else None
            if bare:
                self._report_not_run(job, bare)
                for inv in invs:
                    self._refused_status(job.sha, inv, [bare])
                return {"ok": False, "reasons": [bare]}
        except (ValueError, KeyError) as exc:
            self._report_not_run(job, str(exc))
            return {"ok": False, "reasons": [Why("bad_request", str(exc))]}

        def update_gate(engine, inv):
            done, missing = engine.project_gate(job.pr, job.sha, inv, files=files)
            if inv in failed_inventories:
                self._status(job.sha, "apply", inv, "failure", "a project failed or was refused")
                return False
            description = "all affected playbooks applied or unchanged" if done else "not applied: " + ", ".join(missing)
            # GitLab cannot transition running back to pending. A partial apply is a failed gate.
            state = "success" if done else ("failure" if job.action == "apply" else "pending")
            self._status(job.sha, "apply", inv, state, description[:140])
            return done

        all_pairs = list(pairs)
        selection = [{"inventory": inv, "playbook": name} for inv, name in all_pairs]

        def report_not_run(pending, reason):
            for pending_inv, pending_name in pending:
                notice = (f"Project {render.inline(pending_inv)}/{render.inline(pending_name)} not run: "
                          f"{reason}.")
                self._post_result(job, job.pr, pre.red.text(notice))

        if job.action == "apply" and job.inventory is None and job.playbook is None:
            for inv, name in pairs:
                plan = pre.latest_plan(job.pr, inv, name)
                _, missing = pre.project_gate(job.pr, job.sha, inv, files=files)
                if name not in missing and pre.nothing_left_to_apply(plan, job.sha, inv, name):
                    outcomes[inv, name] = {"ok": True, "reasons": ["nothing to apply"], "skipped": True}
            pairs = [pair for pair in pairs if pair not in outcomes]
        if job.action == "apply":
            for inv, name in pairs:
                plan = pre.latest_plan(job.pr, inv, name)
                out = pre.apply_precheck(job.pr, job.sha, job.user, inv, playbook=name)
                if out is not None:
                    self._refused_status(job.sha, inv, out.reasons)
                    report_not_run([pair for pair in pairs if pair != (inv, name)], "another project failed prechecks")
                    return {"ok": False, "inventories": {inv: {"ok": False, "reasons": out.reasons}}}
                plans[inv, name] = plan
                self._remember_variables(job, plan.get("extra_vars"))
            for inv, name in pairs:
                if plans[inv, name].get("noop"):
                    continue
                reason = pre._lock_conflict(inv, job.pr, job.sha, job.user)
                if reason:
                    self._refused_status(job.sha, inv, [reason])
                    self._report_not_run(job, reason)
                    return {"ok": False, "reasons": [reason]}
        else:
            violations = pre.policy_check()
            if violations:
                self._report_not_run(job, "Policy check failed: " + "; ".join(violations))
                for inv in invs:
                    self._status(job.sha, "plan", inv, "failure", "policy check failed")
                    self._status(job.sha, "apply", inv, "failure", "policy check failed")
                return {"ok": False, "reasons": [Why("policy", v) for v in violations]}
            for inv, name in pairs:
                if (cfg.scope_all(name) or pre.scope_for(files, inv, name).narrow) and isinstance(pre.runner, _NoRunner):
                    pre.runner = self._runner(cfg, checkout, env, self._redactor(cfg, env))
                reaches, resolved[inv, name] = pre.reaches_hosts(job.pr, inv, files, name)
                if reaches:
                    reason = pre._lock_conflict(inv, job.pr, job.sha, job.user)
                    if reason:
                        self._report_not_run(job, reason)
                        return {"ok": False, "reasons": [reason]}

        batch = {"job": job.id, "action": job.action, "sha": job.sha, "at": self.clock(),
                 "projects": selection,
                 "completed_projects": [{"inventory": inv, "playbook": name} for inv, name in outcomes]}
        if pairs:
            # Keep the selection separate from the editable ack, before any host credentials exist.
            self.vcs.post_note(job.pr, "### ferry: selected projects\n\n" +
                               render.marker("project_batch", batch, self.marker_key()))
            with job_credentials(self.bao, self.settings.ssh_user) as creds:
                eng = self._engine(cfg, checkout, {**env, **creds}, job)
                if job.action == "apply":
                    # Recheck the entire batch after credential minting, before its first run.
                    for inv, name in pairs:
                        out = eng.apply_precheck(job.pr, job.sha, job.user, inv, playbook=name)
                        if out is not None or eng.latest_plan(job.pr, inv, name) != plans[inv, name]:
                            reasons = out.reasons if out else [
                                Why("plan_outdated", "latest plan changed since the apply precheck")]
                            self._refused_status(job.sha, inv, reasons)
                            report_not_run([pair for pair in pairs if pair != (inv, name)],
                                           "another project's apply precheck failed")
                            return {"ok": False, "reasons": reasons}
                for index, (inv, name) in enumerate(pairs):
                    eng.stamp = self._project_stamp(job, inv, name, all_pairs, outcomes, batch)
                    if job.action == "plan":
                        out = eng.plan(job.pr, job.sha, job.user, inv, limit=job.limit,
                                       tags=job.tags, skip_tags=job.skip_tags,
                                       resolved=resolved.get((inv, name)), playbook=name, extra_vars=job.extra_vars)
                        self._status(job.sha, "plan", f"{inv}/{name}", "success" if out.ok else "failure",
                                     "plan is clean" if out.ok else "plan failed or refused")
                    else:
                        self._status(job.sha, "apply", inv, "running", f"applying {name}")
                        out = eng.apply(job.pr, job.sha, job.user, inv,
                                        expected_plan=plans[inv, name], playbook=name)
                        # Named projects are deliberately not catch-up tracked: a default-playbook
                        # catch-up could execute different code on the deferred hosts.
                    if out.extra.get("job") != job.id:
                        # Refusals and no-host applies have no run marker on the legacy path.
                        # A named batch must account for each before a later result ends the job.
                        meta = {"inventory": inv, "playbook": name, "sha": job.sha, "at": self.clock(),
                                "clean" if job.action == "plan" else "ok": out.ok, "reasons": out.reasons,
                                **eng.stamp(inv, out.ok, out.reasons)}
                        if job.action == "apply" and out.ok:
                            meta.update(config=plans[inv, name].get("config"),
                                        plan_digest=eng._plan_digest(plans[inv, name]))
                        state = "nothing to apply" if out.ok else "not run"
                        self._post_result(job, job.pr,
                                          f"### ferry {job.action}: {render.inline(inv)}/{render.inline(name)} {state}\n\n" +
                                          render.marker(job.action, meta, self.marker_key()))
                    outcomes[inv, name] = {"ok": out.ok, "reasons": out.reasons, "ran": out.run is not None,
                                           "cause": why_mod.of_outcome(out),
                                           **({"unsaved": True} if out.extra.get("unsaved") is not None else {})}
                    previous = page_outcomes.get(inv)
                    # Match recovery: never hide a failed execution behind a clean sibling.
                    priority = (out.run is not None, not out.ok or out.extra.get("unsaved") is not None)
                    if previous is None or priority >= (
                            previous.run is not None, not previous.ok or previous.extra.get("unsaved") is not None):
                        page_outcomes[inv] = out
                    if not out.ok:
                        failed_inventories.add(inv)
                    update_gate(eng, inv)
                    if not out.ok and job.action == "apply":
                        report_not_run(pairs[index + 1:], f"{render.inline(inv)}/{render.inline(name)} failed")
                        break
        if job.action == "plan":
            for inv in invs:
                # No-host batches may release only before this change has applied anything,
                # and never while a sibling has a current nonempty signed plan.
                pre.release_unused_lock(job.pr, job.sha, inv)
        for inv, out in page_outcomes.items():
            self._settle(job, inv, out.ok, out.reasons, out)
        gates = {inv: update_gate(pre, inv) for inv in invs}
        result = {inv: {"ok": all(outcomes.get((inv, name), {"ok": False})["ok"]
                                 for target_inv, name in all_pairs if target_inv == inv),
                        "reasons": [f"{name}: {reason}"
                                    for target_inv, name in all_pairs if target_inv == inv
                                    for reason in outcomes.get((inv, name), {
                                        "reasons": ["not run after earlier failure"]})["reasons"]],
                        **({"unsaved": True} if any(out.get("unsaved") for (target, _), out in outcomes.items()
                                                    if target == inv) else {}),
                        "cause": next((outcomes[inv, name].get("cause") for target_inv, name in all_pairs
                                       if target_inv == inv and not outcomes.get((inv, name), {"ok": True})["ok"]), None),
                        "playbooks": {name: outcomes.get((inv, name), {"ok": False, "reasons": ["not run after earlier failure"]})
                                      for target_inv, name in all_pairs if target_inv == inv}}
                  for inv in invs}
        for inv in invs:
            if job.action == "plan":
                clean, missing = pre.project_plan_gate(job.pr, job.sha, inv, files=files)
                clean = clean and inv not in failed_inventories
                self._status(job.sha, "plan", inv, "success" if clean else "failure",
                             "affected automatic playbooks planned" if clean else "missing or failed: " + ", ".join(missing))
        return {"ok": all(v["ok"] for v in result.values()), "inventories": result,
                "complete": all(gates.values())}

    @staticmethod
    def _project_stamp(job: Job, inv: str, name: str, selected, outcomes, batch):
        """Stamp a project before posting, so a kill after that post has no unfinished-result gap."""
        def stamp(inventory: str, ok: bool, reasons=()) -> dict:
            rest = [pair for pair in selected if pair not in outcomes and pair != (inv, name)]
            meta = {"job": job.id, "projects": batch["projects"],
                    "completed_projects": batch["completed_projects"]}
            stopped = job.action == "apply" and not ok
            if not rest or stopped:
                ends = {**outcomes, (inv, name): {"ok": ok, "reasons": reasons},
                        **{pair: {"ok": False, "reasons": ["not run"]} for pair in rest}}
                meta["end"] = job_result({"ok": all(o["ok"] for o in ends.values()), "inventories": ends})
                if stopped and rest:
                    meta["not_run_projects"] = [{"inventory": target, "playbook": project}
                                                for target, project in rest]
            return meta
        return stamp

    @staticmethod
    def _not_run_body(skipped: list[str], culprit: str, why: str) -> str:
        names = ", ".join(f"`{i}`" for i in skipped)
        stops, fix = (("there", "Mend the state file") if why == UNSAVED else
                      ("at the first inventory that doesn't apply", f"Fix `{culprit}`"))
        return (f"### ferry apply: {names} not run\n\n`{culprit}` {why}, and ferry stops {stops}. "
                f"Nothing ran against {names}. {fix}, then apply "
                "again, or name an inventory: " + ", ".join(f"`/ferry apply {i}`" for i in skipped) + ".")

    def _collections(self, checkout: Path) -> dict:
        """The change's collections, installed on the executor's side when there is one (#26)."""
        st = self.settings
        if st.galaxy == "skip" or not (checkout / "requirements.yml").is_file():
            return {}
        with because("collections_failed"), tracing.span(
                "ferry.collections", {"ferry.collections.where": "executor" if st.executor_socket else "local"}):
            if st.executor_socket:
                from .executor import install_collections
                path = install_collections(st.executor_socket, checkout, timeout=st.galaxy_timeout_seconds,
                                           server=st.galaxy_server, max_age_days=st.collections_max_age_days)
                return {"ANSIBLE_COLLECTIONS_PATH": galaxy_path(path)}
            return self.workspace.collections(checkout, timeout=st.galaxy_timeout_seconds, server=st.galaxy_server,
                                              max_age_days=st.collections_max_age_days)

    def _drift(self) -> dict:
        self.recover_drift()
        if self.settings.executor_socket and self._drift_recovery_pending:
            return {"ok": True, "skipped": "waiting for executor idle recovery"}
        with tracing.span("ferry.checkout", {"ferry.checkout.ref": "default_branch"}):
            main_dir, sha = self.workspace.main(self.settings.default_branch)
        with because("config_invalid"):
            cfg = config_mod.load(main_dir / "ferry.yaml")
            self._learn(cfg)
            host_env = host_key_env(known_hosts(cfg, main_dir)[0])
        env = {**self._collections(main_dir), **host_env}
        results = {}
        job = self._current
        if cfg.playbooks:
            if job is not None and job.page is None and self.live is not None and self.audit is not None:
                try:
                    job.page = self.live.open_job(
                        {"job": job.id, "row": job.opened, "action": "drift", "repo": self.audit.repo,
                         "change": None, "sha": sha, "user": "schedule", "inventory": None}, self.audit.base_path)
                except Exception:
                    log.exception("couldn't open the drift job page")
            self._page(job, "inventories", [f"{inv.name}/{p.name}" for inv in cfg.inventories
                                            for p in cfg.projects(inv.name) if p.drift])
        for inv in cfg.inventories:
            project_started = {}
            def observed(project, out):
                name = f"{inv.name}/{project}"
                if out is None:
                    project_started[project] = self.clock()
                    self._page(job, "step", f"Checking drift: {name}")
                    return
                self.state.record_job({"action": "drift", "trigger": "schedule", "inventory": inv.name,
                                       "playbook": project, "sha": sha, "started": project_started[project],
                                       "seconds": round(self.clock() - project_started[project], 1),
                                       "result": "ok" if out.ok else "failed", "cause": why_mod.of_outcome(out)})
                rid = (out.extra.get("audit") or {}).get("id")
                self._page(job, "settle", name, "record" if rid else "unrecorded", run=rid,
                           reasons=[] if out.ok else [f"Drift check failed: {name}"],
                           verdict="Drift checked" if out.ok else "Drift check failed")
            held = self.locks.try_acquire(Lock(inv.name, "drift", sha, "schedule", self.clock()))
            if held:
                results[inv.name] = {"skipped": "inventory locked"}
                self.state.record_job({"action": "drift", "trigger": "schedule", "inventory": inv.name,
                                       "sha": sha, "result": "skipped", "started": self.clock(), "seconds": 0})
                continue
            try:
                # Acquire before any credential minting; PR and operator paths recognize string holders.
                with job_credentials(self.bao, self.settings.ssh_user) as creds:
                    job_env = {**env, **creds}
                    red = self._redactor(cfg, job_env)
                    eng = Engine(cfg, main_dir, self._runner(cfg, main_dir, job_env, red), redactor=red, clock=self.clock,
                                 start_guard=self._start_guard, finish_guard=self._finish_guard,
                                 audit=self.audit,
                                 job_url=self.audit.job_url(job.page.id) if job and job.page else "")
                    out = eng.drift(sha, inv.name, write_report=self.settings.drift_write_report,
                                    out_dir=self.workspace.root / "drift" / inv.name, observer=observed)
                    results[inv.name] = {"ok": out.ok, **out.extra} if cfg.playbooks else out.extra
            finally:
                self.locks.release(inv.name, "drift")
        if not cfg.playbooks:
            return {"ok": True, "sha": sha[:12], "drift": results}
        return {"ok": all(r.get("ok", True) for r in results.values()), "sha": sha[:12], "drift": results,
                "cause": next((r.get("cause") for r in results.values() if not r.get("ok", True)), None)}

    # ---- catch-up of deferred hosts (#154) --------------------------------------------------------
    # An apply that skipped hosts a guard deferred leaves them behind the change. ferry tracks them
    # (state.defer_*), and once the change has merged, the catch-up job plans the default branch on just
    # those hosts and applies the ones that plan clean and aren't deferred any more. Only while the
    # default branch is exactly what ferry last applied (same tree as one of the recent clean applies):
    # anything else on it was never planned against these hosts, so they're "superseded" and the next
    # change covers them. Every outcome is appended to the skipping run's audit page and noted on its MR.

    APPLIED_HISTORY = 20

    def _tree(self, path: Path) -> str | None:
        tree = getattr(self.workspace, "tree", None)
        try:
            return tree(path) if callable(tree) else None
        except Exception as e:  # noqa: BLE001 - then only an identical sha counts
            log.warning("couldn't read the tree of %s (%s)", path, type(e).__name__)
            return None

    def _track_deferred(self, job: Job, inv: str, out, plan: dict, checkout: Path) -> list[str] | None:
        """After an apply: add the hosts it skipped (the plan deferred them) or that deferred during it, drop
        pending hosts it just applied cleanly (covered), and remember what it applied. Returns None once all
        of that is saved, else the hosts that catch-up may miss (#194): it stops at the first failure."""
        if out.run is None or "playbook" in plan:
            return None
        now = self.clock()
        tree = self._tree(checkout)
        # A signed late result must retain content identity across a merge commit's new SHA.
        out.extra["tree"] = tree
        deferred = dict(plan.get("deferred") or {}) if isinstance(plan.get("deferred"), dict) else {}
        deferred.update(out.extra.get("deferred") or {})
        skipped = sorted(set(out.extra.get("skipped_deferred") or []) | set(out.extra.get("deferred") or {}))
        done = {h for h, r in out.run.hosts.items() if r.state in ("ok", "changed")}
        run_id = ((out.extra.get("audit") or {}).get("id")) or None
        left = set(skipped)
        try:
            existing = {r["host"]: r for r in self.state.defer_rows(inv)}
            covered = [r for r in existing.values() if r["host"] in done and r.get("pr") != job.pr]
            # Catch-up looks for the default branch among the applied commits: without this one, saved last,
            # it would skip every host that waits here.
            if out.ok:
                left |= set(existing) - done
            for host in skipped:
                d = deferred.get(host) or {}
                old = existing.get(host) or {}
                self.state.defer_put({
                    "inventory": inv, "host": host, "pr": job.pr, "sha": job.sha, "run_id": run_id,
                    "reasons": list(d.get("reasons") or []), "until": d.get("until"),
                    "since": old.get("since") or now, "state": "merge", "next_check": now, "checks": 0,
                    **({"expect": out.expect} if out.expect is not None else {})})
                if not out.ok:
                    left.discard(host)
            for row in covered:
                self.state.defer_drop(inv, row["host"])
                self._followup(row, "covered", [row["host"]], job.sha, note=f"applied by #{job.pr}")
            if out.ok:
                hist = (self.state.applied_get(inv) or {}).get("history") or []
                hist = ([{"sha": job.sha, "tree": tree, "pr": job.pr, "at": now}]
                        + hist)[:self.APPLIED_HISTORY]
                self.state.applied_put(inv, {"history": hist})
        except Exception:
            log.exception("couldn't save what the apply of #%s on %s leaves for catch-up (hosts: %s)", job.pr, inv,
                          ", ".join(sorted(left)) or "none")
            return sorted(left)
        if skipped:
            log.info("#%s: %d deferred host(s) on %s wait for catch-up after the merge", job.pr, len(skipped), inv)
        return None

    def overdue_hosts(self) -> list[dict]:
        limit = self.settings.catchup_overdue_hours * 3600
        now = self.clock()
        return [r for r in self.state.defer_rows() if limit > 0 and now - float(r.get("since") or now) > limit]

    def _followup(self, row: dict, outcome: str, hosts: list[str], sha: str = "", run: str | None = None,
                  note: str = "", mr_note: bool = True) -> None:
        """Record a catch-up outcome on the skipping run's audit page, and (briefly) on its MR."""
        self.metrics.inc("ferry_catchups_total", outcome=outcome)
        rid = row.get("run_id")
        audit_pending = False
        if self.audit is not None and rid:
            try:
                entry = {"at": self.clock(), "outcome": outcome, "hosts": sorted(hosts), "sha": sha}
                if run:
                    entry["run"] = run
                if note:
                    entry["note"] = note
                receipt = self.audit.store.add_followup(rid, entry)
                audit_pending = getattr(receipt, "stored", True) is False
            except Exception as e:  # noqa: BLE001
                audit_pending = True
                log.warning("couldn't record the catch-up of run %s (%s)", rid, type(e).__name__)
        if not mr_note or not row.get("pr") or self.vcs is None:
            return
        red = self._job_red or Redactor(values=list(self.startup_secret_values))
        names = ", ".join(f"`{red.text(h)}`" for h in sorted(hosts)[:20])
        what = {"applied": f"applied {names} from `{self.settings.default_branch}` @ `{sha[:8]}`; they're caught up",
                "superseded": f"{names} not caught up: `{self.settings.default_branch}` has moved on to `{sha[:8]}`, "
                              "which ferry hasn't applied; the next change that plans them covers them",
                "apply_failed": f"applying {names} from `{self.settings.default_branch}` @ `{sha[:8]}` had failures; "
                                "ferry retries on its schedule",
                "not_clean": f"the catch-up plan for {names} wasn't clean; ferry retries on its schedule",
                "covered": f"{names} were applied by a later change; nothing left to catch up",
                "not_merged": f"this {self.noun} closed without merging; {names} have nothing to catch up",
                }.get(outcome, f"{outcome}: {names}")
        link = ""
        if self.audit is not None and rid:
            link = f" · [audit]({self.audit.url(rid)}#catch-up)"
        if audit_pending:
            link += " · the audit record is not stored yet"
        inv = row.get("inventory") or ""
        self._confirm_pages()
        try:
            self.vcs.post_note(int(row["pr"]), f"⏳ **ferry catch-up** (`{inv}`): {what}{link}")
        except Exception as e:  # noqa: BLE001 - a note is a courtesy; the audit page has it
            log.info("couldn't note the catch-up on #%s (%s)", row.get("pr"), type(e).__name__)

    def catchup_tick(self) -> list[str]:
        """Move merged changes' hosts to pending, drop closed ones, queue a catch-up for each inventory
        with a host due. Returns the inventories queued."""
        now = self.clock()
        interval = self.settings.catchup_interval_minutes * 60
        states: dict[int, str] = {}
        due: set[str] = set()
        for row in self.state.defer_rows():
            if row.get("state") == "merge":
                pr = int(row.get("pr") or 0)
                if pr not in states:
                    try:
                        states[pr] = self.vcs.get_change_request(pr).state
                    except Exception as e:  # noqa: BLE001 - ask again next tick
                        log.info("catch-up: couldn't read #%s (%s)", pr, type(e).__name__)
                        states[pr] = "unknown"
                if states[pr] == "merged":
                    row.update(state="pending", merged_at=now)
                    self.state.defer_put(row)
                elif states[pr] == "closed":
                    self.state.defer_drop(row["inventory"], row["host"])
                    self._followup(row, "not_merged", [row["host"]], mr_note=False)
                    continue
            if row.get("state") == "pending" and interval > 0 and float(row.get("next_check") or 0) <= now:
                due.add(row["inventory"])
        queued = []
        for inv in sorted(due):
            with self._intake_lock(self._catchup_mutex):
                if inv in self._catchup_queued:
                    continue
                self._catchup_queued.add(inv)
            code, _ = self._enqueue(Job("catchup", inventory=inv, user="ferry catch-up"))
            if code >= 300:
                with self._intake_lock(self._catchup_mutex):
                    self._catchup_queued.discard(inv)
            else:
                queued.append(inv)
        return queued

    def _next_check(self, until: str | None, now: float) -> float:
        interval = max(60.0, self.settings.catchup_interval_minutes * 60)
        at = parse_time(until) if until else None
        return at if at is not None and at > now else now + interval

    def _catchup(self, job: Job) -> dict:
        """#159: the inventory stays marked (queued or running) until this job ends, so a tick while it
        runs doesn't queue a second catch-up for the same hosts."""
        inv = job.inventory or ""
        try:
            return self._catchup_run(inv)
        finally:
            with self._intake_lock(self._catchup_mutex):
                self._catchup_queued.discard(inv)

    def _postpone_blocked_catchup(self, inv):
        now = self.clock()
        retry = now + max(60.0, self.settings.catchup_interval_minutes * 60)
        for row in self.state.defer_rows(inv):
            if row.get("state") == "pending" and float(row.get("next_check") or 0) <= now:
                row["next_check"] = retry
                self.state.defer_put(row)

    def _catchup_run(self, inv: str) -> dict:
        blocked = self.inventory_blocks.refusal(inv)
        if blocked:
            self._postpone_blocked_catchup(inv)
            return {"ok": False, "skipped": "inventory blocked", "reasons": [blocked]}
        now = self.clock()
        rows = [r for r in self.state.defer_rows(inv)
                if r.get("state") == "pending" and float(r.get("next_check") or 0) <= now]
        if not rows:
            return {"ok": True, "skipped": "nothing due"}
        if not self.switches()["apply"]:
            for r in rows:
                r["next_check"] = now + max(60.0, self.settings.catchup_interval_minutes * 60)
                self.state.defer_put(r)
            return {"ok": True, "skipped": "apply disabled"}
        with tracing.span("ferry.checkout", {"ferry.checkout.ref": "default_branch"}):
            main_dir, sha = self.workspace.main(self.settings.default_branch)
        with because("config_invalid"):
            cfg = config_mod.load(main_dir / "ferry.yaml")
        if cfg.playbooks:
            # Legacy pending rows have no playbook identity. A named first project may differ
            # from the playbook that deferred them, so retire them without running anything.
            for row in rows:
                self.state.defer_drop(inv, row["host"])
                self._followup(row, "superseded", [row["host"]], sha,
                               note="named project configuration: re-plan deferred hosts explicitly")
            return {"ok": True, "skipped": "named projects require explicit deferred-host plans"}
        self._learn(cfg)
        if inv not in [i.name for i in cfg.inventories]:
            for r in rows:
                self.state.defer_drop(inv, r["host"])
                self._followup(r, "superseded", [r["host"]], sha, note="inventory no longer in ferry.yaml")
            return {"ok": True, "superseded": [r["host"] for r in rows]}
        tree = self._tree(main_dir)
        hist = (self.state.applied_get(inv) or {}).get("history") or []
        if not any(h.get("sha") == sha or (tree and h.get("tree") == tree) for h in hist):
            by_run: dict = {}
            for r in rows:
                self.state.defer_drop(inv, r["host"])
                by_run.setdefault((r.get("run_id"), r.get("pr")), []).append(r)
            for group in by_run.values():
                self._followup(group[0], "superseded", [r["host"] for r in group], sha)
            return {"ok": True, "superseded": [r["host"] for r in rows]}
        held = self.locks.try_acquire(Lock(inv, "catchup", sha, "schedule", now))
        if held and isinstance(held.holder, int) and held.holder:
            # The merged change's own lock, before its close event released it (or another closed one):
            # stale, as for a plan. Anything still open, or that can't be read, keeps it.
            try:
                stale = not self.vcs.get_change_request(held.holder).open
            except Exception:  # noqa: BLE001
                stale = False
            if stale:
                self.locks.release(inv, held.holder)
                held = self.locks.try_acquire(Lock(inv, "catchup", sha, "schedule", now))
        if held:
            for r in rows:
                r["next_check"] = now + max(60.0, self.settings.catchup_interval_minutes * 60)
                self.state.defer_put(r)
            return {"ok": True, "skipped": "inventory locked"}
        result: dict = {"ok": True, "sha": sha[:12], "applied": [], "deferred": [], "not_clean": [],
                        "apply_failed": []}
        try:
            blocked = self.inventory_blocks.refusal(inv)
            if blocked:
                self._postpone_blocked_catchup(inv)
                return {"ok": False, "skipped": "inventory blocked", "reasons": [blocked]}
            with because("config_invalid"):
                host_env = host_key_env(known_hosts(cfg, main_dir)[0])
            env = {**self._collections(main_dir), **host_env}
            with job_credentials(self.bao, self.settings.ssh_user) as creds:
                job_env = {**env, **creds}
                red = self._redactor(cfg, job_env)
                eng = Engine(cfg, main_dir, self._runner(cfg, main_dir, job_env, red), redactor=red,
                             clock=self.clock, audit=self.audit,
                             live=JobLive(self, None) if self.live is not None else None,
                             apply_guard=self.inventory_blocks.refusal,
                             apply_context=lambda *args, **meta: self._execution(*args, env=job_env, **meta),
                             start_guard=self._start_guard, finish_guard=self._finish_guard)
                by_run: dict = {}
                for r in rows:
                    by_run.setdefault((r.get("run_id"), r.get("pr")), []).append(r)
                for (run_id, pr), group in by_run.items():
                    self._catchup_group(eng, inv, sha, run_id, pr, group, result)
        finally:
            self.locks.release(inv, "catchup")
        result["ok"] = not result["apply_failed"]
        return result

    def _catchup_group(self, eng: Engine, inv: str, sha: str, run_id, pr, group: list[dict], result: dict) -> None:
        now = self.clock()
        retry = now + max(60.0, self.settings.catchup_interval_minutes * 60)
        hosts = [r["host"] for r in group]
        expect = next((r["expect"] for r in group if isinstance(r.get("expect"), dict)), None)  # #158
        plan, plan_rid = eng.catchup(sha, inv, hosts, check=True, change=pr, catchup_of=run_id, expect=expect)
        ready, still, bad = [], [], []
        for r in group:
            h = plan.hosts.get(r["host"])
            r["checks"] = int(r.get("checks") or 0) + 1
            if h is not None and h.state == "deferred":
                d = h.deferred or {}
                news = (list(d.get("reasons") or []), d.get("until"))
                if r["checks"] == 1 or news != (r.get("reasons"), r.get("until")):
                    still.append(r["host"])  # recorded when it's news, not on every re-check
                r.update(reasons=news[0], until=news[1], next_check=self._next_check(news[1], now))
                self.state.defer_put(r)
                result["deferred"].append(r["host"])
            elif h is not None and h.state in ("ok", "changed") and plan.rc in (0, 2, 4):
                ready.append(r)
            else:
                r["next_check"] = retry
                self.state.defer_put(r)
                bad.append(r["host"])
        if still:
            # On the audit page only: a long print re-checked every few minutes would flood the MR.
            self._followup(group[0], "deferred", still, sha, run=plan_rid, mr_note=False)
        if bad:
            result["not_clean"] += bad
            self._followup(group[0], "not_clean", bad, sha, run=plan_rid)
        if not ready:
            return
        ap, apply_rid = eng.catchup(sha, inv, [r["host"] for r in ready], check=False, change=pr, catchup_of=run_id,
                                    expect=expect)
        applied, failed, again = [], [], []
        for r in ready:
            h = ap.hosts.get(r["host"])
            if h is not None and h.state in ("ok", "changed"):
                self.state.defer_drop(inv, r["host"])
                applied.append(r["host"])
            elif h is not None and h.state == "deferred":
                d = h.deferred or {}
                r.update(reasons=list(d.get("reasons") or []), until=d.get("until"),
                         next_check=self._next_check(d.get("until"), now))
                self.state.defer_put(r)
                again.append(r["host"])
            else:
                r["next_check"] = retry
                self.state.defer_put(r)
                failed.append(r["host"])
        if applied:
            result["applied"] += applied
            self._followup(group[0], "applied", applied, sha, run=apply_rid)
        if again:
            result["deferred"] += again
            self._followup(group[0], "deferred", again, sha, run=apply_rid, mr_note=False)
        if failed:
            result["apply_failed"] += failed
            result.setdefault("cause", why_mod.of_run(ap))
            self._followup(group[0], "apply_failed", failed, sha, run=apply_rid)

    def catchup_scheduler(self, stop: threading.Event, tick: float = 60.0) -> None:
        while not stop.wait(tick):
            try:
                self.catchup_tick()
            except Exception:  # noqa: BLE001 - the schedule keeps going
                log.exception("catch-up tick failed")

    def _report_error(self, job: Job, error: str) -> None:
        # The job's own redactor (ferry.yaml patterns, its credentials and vault password), or, if the
        # job failed before it had one, the built-in patterns and the service's environment.
        red = self._job_red or Redactor(values=list(self.startup_secret_values))
        why = (f"ferry couldn't finish: `{red.text(error)[:500]}`. Check the service log, then try "
               f"`/ferry {job.action}` again.")
        self._page_reason(job, why)
        try:
            self._post_result(job, job.pr, f"### ferry {job.action}: error\n\n{why}")
        except Exception:
            log.exception("couldn't report the error on #%s", job.pr)

    def worker(self, stop: threading.Event) -> None:
        """Runs jobs until the stop. No error ends it: a ferry without a worker would go on taking comments."""
        while not stop.is_set():
            try:
                return self._work(stop)
            except Fenced:
                return
            except Exception:
                log.exception("the worker goes on after an error")
                stop.wait(1)

    def _work(self, stop: threading.Event) -> None:
        while not stop.is_set():
            persistence = getattr(self.state, "persistence", None)
            if persistence:
                if persistence.failure:
                    return
                if not persistence.ready():
                    stop.wait(1)
                    continue
                if persistence.scan_pending and self.clock() >= getattr(self, "_scan_at", 0):
                    delay = getattr(self, "_scan_delay", 1)
                    try:
                        ticket = persistence.scan_ticket()
                        complete = self.scan_changes()
                        if complete:
                            persistence.scanned(ticket)
                            self._scan_delay = 1
                        else:
                            self._scan_delay = min(60, delay * 2)
                        self._scan_at = self.clock() + delay
                    except Fenced:
                        return
                    except Exception:
                        self._scan_at = self.clock() + delay
                        self._scan_delay = min(60, delay * 2)
                        log.warning("open-change recovery scan unavailable; retry in %ss", delay)
                    # A full queue or an unreadable listing never prevents queued work.
            if self._left or self._left_unread:
                self._run_left()
            # Here, so never beside a running job.
            if self.clock() >= self._reread_at:
                self.recover_acks(only=self._unread)
            if self._unclosed and self.clock() >= self._reclose_at:
                try:
                    self._close_rows()
                except Exception as e:
                    log.warning("couldn't save how %d job(s) ended (%s): trying again later", len(self._unclosed),
                                type(e).__name__)
            try:
                job = self.jobs.get(timeout=1)
            except queue.Empty:
                continue
            with self._intake_lock(self._enqueue_mutex):
                if job is None or stop.is_set():
                    break
                self._active = job
            self.run_job(job)

    def drift_scheduler(self, stop: threading.Event) -> None:
        interval = self.settings.drift_interval_hours * 3600
        if interval <= 0:
            return
        while not stop.wait(interval):
            try:
                self._enqueue(Job("drift"))
            except Exception:  # noqa: BLE001 - the schedule keeps going
                log.exception("couldn't queue the scheduled drift run")


def _audit_get(handler, service: Service, path: str, query: dict) -> None:
    """GET /runs, /runs/<id>, /runs/<id>/{record.json,events.jsonl,output.txt} (#152). Read-only:
    there is no route that changes or removes a record."""
    if getattr(service, "standby", False):
        return handler._send(503, STANDBY)
    from . import audit as audit_mod
    ok, who = service.audit_auth.check(handler.headers)
    if not ok:
        return handler._send(401 if who == "sign-in required" else 403, who)
    base = service.audit.base_path
    if path == "/runs/live.js":  # #156: the live page's script (CSP: scripts from this origin only)
        from importlib.resources import files
        data = files("ferry").joinpath("static/live.js").read_bytes()
        return handler._send_bytes(200, data, "text/javascript; charset=utf-8", {"Cache-Control": "private, max-age=300"})
    m = re.fullmatch(r"/runs/([0-9A-Z]{26})/events", path)
    if m:
        return _live_events(handler, service, m.group(1), query, who)
    m = re.fullmatch(r"/runs/job/([0-9A-Z]{26})(?:/(events|[0-9A-Z]{26}))?", path)
    if m:
        return _job_page(handler, service, m.group(1), m.group(2), query, who)
    if path in ("/runs", "/runs/"):
        repo = (query.get("repo") or [None])[0] or None
        raw = (query.get("change") or query.get("pr") or query.get("mr") or [""])[0]
        try:
            change = int(raw) if raw else None
        except ValueError:
            return handler._send(400, "bad change number")
        rows = service.audit.store.list(repo, change)
        running = [r for r in (service.live.running() if getattr(service, 'live', None) else [])
                   if (not repo or r.meta.get("repo") == repo) and (change is None or r.meta.get("change") == change)]
        return handler._send_bytes(200, audit_mod.render_index(rows, repo, change, base, running).encode(),
                                   "text/html; charset=utf-8")
    m = re.fullmatch(r"/runs/([0-9A-Z]{26})(?:/(record\.json|events\.jsonl|output\.txt))?", path)
    stored = service.audit.store.get(m.group(1)) if m else None
    if stored is None and m and not m.group(2) and getattr(service, 'live', None) is not None:
        # #156: a run still going is its live page; one that ended without a record says so.
        from .live import render_ended_page, render_live_page
        run = service.live.get(m.group(1))
        if run is not None and run.ended is None:
            log.info("live run %s read by %s", run.id, who)
            page = render_live_page(run, base, audit_mod._page)
            followups = service.audit.store.followups(m.group(1))
            if followups:
                page = page.replace("</main>", audit_mod._followups_html(followups, base) + "</main>", 1)
            return handler._send_bytes(200, page.encode(),
                                       "text/html; charset=utf-8")
        row = service.audit.store.live_get(m.group(1))
        if row is not None and (run is None or run.sealed is None):
            page = render_ended_page(row, run, base, audit_mod._page)
            followups = service.audit.store.followups(m.group(1))
            if followups:
                page = page.replace("</main>", audit_mod._followups_html(followups, base) + "</main>", 1)
            return handler._send_bytes(200, page.encode(),
                                       "text/html; charset=utf-8")
    if stored is None and m and not m.group(2):
        followups = service.audit.store.followups(m.group(1))
        if followups:
            # Old/CLI runs may have no execution record. Show real follow-ups without inventing one.
            page = audit_mod._page("Run follow-ups", "<h1>Run follow-ups</h1><p>No execution record was "
                "stored for this run. These follow-ups do not certify its execution or outcome.</p>" +
                audit_mod._followups_html(followups, base))
            return handler._send_bytes(200, page.encode(), "text/html; charset=utf-8")
    if stored is None:
        return handler._send(404, "not found")
    log.info("audit %s read by %s", stored.id, who)
    part = m.group(2)
    if part == "record.json":
        return handler._send_bytes(200, stored.data, "application/json", {"Digest": "sha-256=" + stored.sha256})
    if part in ("events.jsonl", "output.txt"):
        try:
            rec = stored.record()
        except ValueError:
            return handler._send(500, "record unreadable")
        text = rec.get("events" if part == "events.jsonl" else "log") or ""
        name = f"ferry-{rec.get('action', 'run')}-{stored.id}-{part}"
        return handler._send_bytes(200, text.encode(), "text/plain; charset=utf-8",
                                   {"Content-Disposition": f'inline; filename="{name}"'})
    _send_record(handler, service, stored)


def _send_record(handler, service: Service, stored) -> None:
    from . import audit as audit_mod
    page = audit_mod.render_run(stored, service.audit.base_path, service.audit.store.followups(stored.id),
                                live=service.audit.store.live_get(stored.id))
    handler._send_bytes(200 if stored.intact else 409, page.encode(), "text/html; charset=utf-8")


def _job_page(handler, service: Service, pid: str, part: str | None, query: dict, who: str) -> None:
    """GET /runs/job/<id> (#198): what a job waits for, prepares or ended with. Its only run, live or recorded,
    is shown here and not redirected to: this address is what the browser asks again, and the run's own doesn't
    know how the job ends. `part`: "events", its stream; a run's id, that run while it is live, else the job."""
    from . import audit as audit_mod
    from .job_page import render_job_page
    from .live import render_live_page
    hub = getattr(service, 'live', None)
    page = hub.job(pid, service.audit.base_path) if hub is not None else None
    if page is None:
        return handler._send(404, "not found")
    if part == "events":
        last = _last_event(handler, query)
        return _stream(handler, service, hub.job_stream(pid, last), f"job page {pid} followed by {who} after {last}")
    with page.cond:
        rid, over = page.target(part), page.ended is not None
    run = hub.get(rid) if rid and not over else None
    stored = service.audit.store.get(rid) if rid and over else None
    log.info("job page %s%s read by %s", pid, f" with run {rid}" if rid else "", who)
    if run is not None:
        return handler._send_bytes(200, render_live_page(run, page.base, audit_mod._page, page).encode(),
                                   "text/html; charset=utf-8")
    if stored is not None:
        return _send_record(handler, service, stored)
    handler._send_bytes(200, render_job_page(page, audit_mod._page).encode(), "text/html; charset=utf-8")


def _last_event(handler, query: dict) -> int:
    raw = handler.headers.get("Last-Event-ID") or (query.get("after") or ["0"])[0]
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _live_events(handler, service: Service, rid: str, query: dict, who: str) -> None:
    """GET /runs/<id>/events (#156): the run's stream as server-sent events. Resumes after Last-Event-ID
    (or ?after=N, the page's snapshot), heartbeats every 15 s, ends with the seal. A stream holds its
    connection open, so it gives back its general connection slot and counts against the live caps."""
    from .live import sse
    hub = getattr(service, 'live', None)
    if hub is None:
        return handler._send(404, "not found")
    last = _last_event(handler, query)
    if hub.get(rid) is None and service.audit.store.live_get(rid) is None:
        stored = service.audit.store.get(rid)
        if stored is None:
            return handler._send(404, "not found")
        # A record from before live pages: it is already sealed.
        frames = iter([sse(None, "seal", json.dumps({"op": "seal", "sha256": stored.sha256,
                                                    "url": service.audit.url(rid)}))])
    else:
        frames = hub.stream(rid, last)
    _stream(handler, service, frames, f"live stream {rid} opened by {who} after {last}")


def _stream(handler, service: Service, frames, what: str) -> None:
    """Send server-sent events until they end, ferry stops or the browser goes away."""
    from .live import TooMany
    try:
        first = next(frames)
    except TooMany as e:
        return handler._send_bytes(503, (str(e) + "\n").encode(), "text/plain", {"Retry-After": "30"})
    except StopIteration:
        first = b""
    log.info("%s", what)
    handler.send_response(200)
    for k, v in {**_AUDIT_HEADERS, "Content-Type": "text/event-stream; charset=utf-8",
                 "Cache-Control": "private, no-store, no-transform", "X-Accel-Buffering": "no"}.items():
        handler.send_header(k, v)
    handler.end_headers()
    release = getattr(handler.server, "detach", None)
    if callable(release):
        release()
    try:
        if first:
            handler.wfile.write(first)
            handler.wfile.flush()
        for frame in frames:
            stopping = getattr(service, "stopping", None)
            if stopping is not None and stopping.is_set():
                break
            handler.wfile.write(frame)
            handler.wfile.flush()
    except (OSError, ValueError):  # the browser went away
        pass
    finally:
        close = getattr(frames, "close", None)
        if callable(close):
            close()
        handler.close_connection = True


def make_audit_handler(service: Service):
    """The audit pages' own listener (FERRY_AUDIT_PORT): /runs only, plus /healthz."""

    class AuditHandler(BaseHTTPRequestHandler):
        server_version = "ferry"
        timeout = service.settings.request_timeout_seconds
        _send = _send_text
        _send_bytes = _send_raw

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/healthz":
                return self._send(200, "ok")
            if url.path == "/runs" or url.path.startswith("/runs/"):
                return _audit_get(self, service, url.path, urllib.parse.parse_qs(url.query))
            self._send(404, "not found")

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

    return AuditHandler


_AUDIT_HEADERS = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; "
                                             "connect-src 'self'; base-uri 'none'; form-action 'none'; "
                                             "frame-ancestors 'none'",
                  "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                  "Cache-Control": "private, no-store", "X-Robots-Tag": "noindex"}


def _send_raw(self, status: int, data: bytes, ctype: str, extra: dict | None = None) -> None:
    self.send_response(status)
    self.send_header("Content-Type", ctype)
    self.send_header("Content-Length", str(len(data)))
    for k, v in {**_AUDIT_HEADERS, **(extra or {})}.items():
        self.send_header(k, v)
    self.end_headers()
    self.wfile.write(data)


def _send_text(self, status: int, text: str, ctype: str = "text/plain") -> None:
    data = (text + "\n").encode()
    self.send_response(status)
    self.send_header("Content-Type", ctype)
    self.send_header("Content-Length", str(len(data)))
    if urllib.parse.urlsplit(self.path).path.startswith("/api/"):
        from .api import API
        self.send_header("Ferry-API", str(API))
    self.end_headers()
    self.wfile.write(data)


def make_handler(service: Service, max_body: int | None = None):
    max_body = max_body or service.settings.max_body_bytes

    class Handler(BaseHTTPRequestHandler):
        server_version = "ferry"
        # Socket timeout for every read and write: a client that stalls (slowloris) is dropped.
        timeout = service.settings.request_timeout_seconds

        _send = _send_text
        _send_bytes = _send_raw

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            path, query = url.path, urllib.parse.parse_qs(url.query)
            if path == "/api/version":
                from .api import advertised
                if query:
                    return self._send(400, json.dumps({"error": "unknown field: " + sorted(query)[0]}), "application/json")
                self._send(200, json.dumps(advertised(service)), "application/json")
            elif path == "/readyz":
                self._send(*service.readiness())
            elif path == "/healthz":
                # No error text here: it can name internal hosts and paths, and /healthz is unauthenticated.
                last = {k: service.last_job[k] for k in ("job", "pr", "ok", "seconds") if k in service.last_job}
                sw = service.switches()
                persistence = getattr(service.state, "persistence", None)
                standby = service.standby or bool(persistence and not persistence.accepting())
                self._send(200, json.dumps({"ok": True, "standby": standby,
                                            "queued": None if standby else service.jobs.qsize(), "last_job": last,
                                            "switches": {k: sw[k] for k in ("plan", "apply", "autoplan")}}))
            elif path == "/metrics":
                self._send(200, service.render_metrics().rstrip("\n"), "text/plain; version=0.0.4; charset=utf-8")
            elif path == "/jobs":
                if service.standby:
                    return self._send(503, STANDBY)
                # Read-only job history: action, PR, short SHA, user, inventory, result, timing. No
                # error text or refusal reasons (unauthenticated, like /healthz): `cause` has only why.CAUSES.
                try:
                    limit = min(max(int((query.get("limit") or ["50"])[0]), 1), 200)
                except ValueError:
                    return self._send(400, "bad limit")
                history = [{**j, "cause": why_mod.known(j["cause"])} for j in service.state.jobs(limit)]
                self._send(200, json.dumps({"jobs": history,
                                            "active": service.active_jobs(),
                                            "inventory_blocks": [{k: r.get(k) for k in ("inventory", "code", "run_id", "job", "at")}
                                                                 for r in service.state.blocks()]}), "application/json")
            elif (path == "/runs" or path.startswith("/runs/")) and (service.audit or service.settings.audit_db or service.settings.audit_url) and not service.settings.audit_port:
                _audit_get(self, service, path, query)
            else:
                self._send(404, "not found")

        def _refuse(self, status: int, text: str) -> None:
            service.count_reject(status, text)
            self._send(status, text)

        def do_POST(self):
            is_run = self.path == "/api/runs" or self.path.startswith("/api/runs/")
            is_webhook = self.path == "/webhook" and service.settings.mode == "webhook"
            if not is_webhook and not (is_run and service.runs):
                return self._send(404, "not found")
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                return self._refuse(411, "Content-Length required")
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length <= 0 or length > max_body:
                self.close_connection = True  # don't read (or wait for) a body we refuse
                return self._refuse(413 if length > max_body else 400, "bad length")
            body = self.rfile.read(length)
            if len(body) != length:
                return  # the client went away mid-body
            if is_run:
                status, data = service.runs.request(self.path, self.headers, body)
                return self._send(status, json.dumps(data), "application/json")
            answered = False

            def respond(status, text):
                nonlocal answered
                answered = True
                try:
                    self._send(status, text)
                except OSError:
                    log.info("webhook client disconnected")

            result = service.receive(self.headers, body, respond)
            if not answered:
                respond(*result)

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

    return Handler


NO_RESULT = "ferry didn't report a result; check the service log."
# On a job's page after a restart (#198): while the change can't be read or told, and when only the page is behind.
CHECKING = ("ferry restarted, and can't read yet how this job ended, or can't tell the change. It tries again every "
            "minute.")
PAGE_LOST = "ferry stopped before it saved the end of this page. The comment on the change says how the job ended."
STANDBY = "another ferry owns the state file, try again later"
STOPPING = "ferry is stopping, try again later"


class BoundedHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a cap on concurrent connections: past it, new ones are closed at once
    instead of each getting a thread."""

    # server_close joins every handler, including detached live streams, before ownership ends.
    daemon_threads = False

    def __init__(self, addr, handler, max_connections: int = 32):
        self._size = max_connections
        self._slots = threading.BoundedSemaphore(max_connections)
        self._local = threading.local()
        self._open: set = set()  # client sockets a handler still works on
        self._open_mutex = threading.Lock()
        self._run_mutex = threading.Lock()
        self._serving = self._stopped = False
        super().__init__(addr, handler)

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        with self._run_mutex:
            if self._stopped:
                return
            self._serving = True
        super().serve_forever(poll_interval)

    def stop(self) -> None:
        """shutdown() that also works on a server that never served: there, shutdown() waits forever."""
        with self._run_mutex:
            self._stopped = True
            serving = self._serving
        if serving:
            self.shutdown()

    def finish_requests(self, seconds: float) -> None:
        """After stop(): give open requests `seconds`, then disconnect their clients and wait for the
        handlers. A client that is slow on purpose can't hold up the stop; a handler that still works
        (an upstream call, a database read) is always waited for."""
        self.drain(seconds)
        with self._open_mutex:
            clients = list(self._open)
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)  # its reads end and its writes fail
            except OSError:  # already gone
                pass
        self.server_close()

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            log.warning("too many connections: dropped one from %s", client_address[0])
            self.shutdown_request(request)
            return
        with self._open_mutex:
            self._open.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            # A handler thread that never started: server_close() would raise when it joins it.
            reap = getattr(self._threads, "reap", None)
            if callable(reap):
                reap()
            self._forget(request)
            self._slots.release()
            raise

    def _forget(self, request) -> None:
        with self._open_mutex:
            self._open.discard(request)

    def process_request_thread(self, request, client_address):
        self._local.detached = False
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._forget(request)
            if not self._local.detached:
                self._slots.release()

    def drain(self, seconds: float) -> None:
        """Wait for the requests still being answered, at most `seconds` in all."""
        end = time.monotonic() + seconds
        for _ in range(self._size):
            if not self._slots.acquire(timeout=max(0.0, end - time.monotonic())):
                log.warning("stopped with requests still being handled")
                return

    def detach(self) -> None:
        """A long-lived response (a live stream, #156) gives back its slot: the live caps bound those."""
        if not getattr(self._local, "detached", True):
            self._local.detached = True
            self._slots.release()


REFUSED_SECONDS = 90.0  # S3: how long a waiting copy goes on asking a store that refuses it
STOP_REQUEST_SECONDS = 5.0  # what open requests get on a stop, before their clients are disconnected


def serve(service: Service, host: str = "0.0.0.0", port: int = 8080) -> None:
    tracing.setup()  # #134: only with an OTLP endpoint in the OTEL_* environment
    stop = service.stopping
    webhook = service.settings.mode == "webhook"
    httpd: BoundedHTTPServer | None = None
    audit_httpd = None
    background = []  # started threads only: joining any other raises
    stopper: threading.Thread | None = None
    startup_errors = []
    ownership_reported = threading.Event()
    ownership_mutex = threading.Lock()
    ownership_log_done = threading.Event()
    ownership_log_done.set()
    completed = threading.Event()
    guardian = None

    def recover():
        service.open_stores()
        persistence = getattr(service.state, "persistence", None)
        if persistence:
            persistence.recovered(service)
        service.inventory_blocks.recover(startup=True)
        if webhook and (not persistence or persistence.ready()):
            service.recover_unlocks()  # before the worker: closed changes whose locks it left (#196)
            service.recover_acks()  # and jobs the last run left queued or running (#89)
        if service.live is not None:
            service.live.recover()  # live pages the last run left open (#156)

    def work():
        """The worker, once no other ferry works on this state file: in a rolling update the old one may
        still be finishing its job (#175). Until then refuse new work before deduplication."""
        if not mine:
            log.warning("another ferry still works on this state file: jobs wait until it has stopped")
            from .s3state import Away
            away, refused_since = None, None
            while not stop.is_set():
                try:
                    claimed = service.state.claim()
                    if away:
                        log.info("S3 answers again")
                    away = refused_since = None
                    if claimed:
                        break
                except OSError:
                    log.exception("cannot claim the state file; still refusing work")
                except Exception as error:
                    reason = error.reason if isinstance(error, Away) else None
                    if reason not in ("denied", "refused"):
                        refused_since = None
                    elif refused_since is None:
                        refused_since = time.monotonic()
                    # An outage ends by itself: with this copy gone, only the platform would decide whether one
                    # waits when the store is back. A refusal gets time for a rotated key to be loaded again.
                    if reason != "unavailable" and (refused_since is None or
                                                    time.monotonic() - refused_since > REFUSED_SECONDS):
                        return give_up("cannot claim S3 ownership", error)
                    if away != reason:
                        log.warning("this copy goes on waiting for the lease: %s", error)
                    away = reason
                if stop.wait(1):
                    return
            if stop.is_set():
                return
            try:
                recover()
            except Exception as error:
                return give_up("cannot initialize owned databases", error)
            service.standby = False
        persistence = getattr(service.state, "persistence", None)
        if persistence:
            while not stop.is_set() and not persistence.ready():
                if persistence.failure:
                    return give_up("S3 ownership failed", persistence.failure)
                if stop.wait(1):
                    return
            if stop.is_set():
                return
            if webhook:
                service.recover_unlocks()
                service.recover_acks()
        if webhook:
            try:
                start(service.drift_scheduler, stop, name="ferry-drift")
                start(service.catchup_scheduler, stop, name="ferry-catchup")
            except Exception as error:
                return give_up("cannot start the schedulers", error)
            service.worker(stop)

    def start(target, *args, name: str | None = None) -> threading.Thread:
        thread = threading.Thread(target=target, args=args, daemon=True, name=name)
        thread.start()
        background.append(thread)
        return thread

    def give_up(what: str, error: Exception) -> None:
        """The worker can't work: stop, and let serve() raise."""
        persistence = getattr(service.state, "persistence", None)
        if persistence and persistence.failure and persistence.remote.confirmed_at is not None:
            return ownership_failed(persistence)
        from .s3state import UnsafeStateBucket
        if not isinstance(error, UnsafeStateBucket):
            log.exception(what)
        startup_errors.append(error)
        # Not terminate(): that starts a thread, and running out of threads may be why we are here.
        stop.set()
        if httpd is not None:
            httpd.stop()  # fine from the worker: only the serving thread can't call it

    def ownership_failed(persistence):
        with ownership_mutex:
            first = not ownership_reported.is_set()
            if first:
                ownership_reported.set()
                ownership_log_done.clear()
                startup_errors.append(persistence.failure)
        stop.set()
        if not first:
            return
        def report():
            try:
                log.error('S3 owner stopped: %s', persistence.failure_note or str(persistence.failure))
            finally:
                ownership_log_done.set()
        try:
            threading.Thread(target=report, name='ferry-owner-error', daemon=True).start()
        except RuntimeError:
            ownership_log_done.set()
        if httpd is not None:
            try:
                threading.Thread(target=httpd.stop, name='ferry-owner-http-stop', daemon=True).start()
            except RuntimeError:
                pass  # The independent terminal deadline remains armed.

    def watch_ownership():
        # Do not use the stopping event: a healthy SIGTERM can precede lease
        # failure in claim, HTTP drain or release. Supervise until all cleanup
        # ends, but never bound a dispatched job's result archival.
        while not completed.wait(.2):
            persistence = getattr(service.state, "persistence", None)
            if not persistence.failure or getattr(service, '_active', None) is not None:
                continue
            ownership_failed(persistence)
            if completed.wait(10):
                return
            servers = [server for server in (httpd, audit_httpd) if server is not None]
            for server in servers:
                with server._open_mutex:
                    clients = list(server._open)
                for client in clients:
                    try:
                        client.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    client.close()
            try:
                persistence.directory.cleanup()
            finally:
                # A blocked log sink must not defeat the terminal exit bound.
                flushed = threading.Event()
                def flush():
                    try:
                        logging.shutdown()
                    finally:
                        flushed.set()
                try:
                    threading.Thread(target=flush, name='ferry-terminal-log', daemon=True).start()
                    flushed.wait(.5)
                finally:
                    os._exit(1)

    def join_service_thread(thread):
        persistence = getattr(service.state, "persistence", None)
        if not persistence:
            thread.join()
            return
        while thread.is_alive():
            thread.join(timeout=.2)
            if persistence.failure and getattr(service, '_active', None) is None:
                return

    def finish():
        """The running job ends, however long the runtime lets it; the port stays open for operator
        leases and the pages until then."""
        log.info("stopping: the running job ends first, queued ones don't start")
        if worker is not None:
            try:
                service.tell_waiting()
            except Exception:  # the next start tells them
                log.exception("couldn't tell all waiting jobs")
            join_service_thread(worker)
        httpd.stop()

    def terminate(signum, frame):
        nonlocal stopper
        if not stop.is_set():
            stop.set()
            if httpd is not None:  # stop() waits for serve_forever(): not on this thread
                thread = threading.Thread(target=finish, daemon=True, name="ferry-stop")
                thread.start()
                stopper = thread

    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, terminate)
    worker = None
    try:
        persistence = getattr(service.state, "persistence", None)
        if persistence:
            # Claim and recovery can wait on network I/O. Keep liveness and the
            # independent failure watcher available throughout that wait.
            mine = False
            service.standby = True
            guardian = threading.Thread(target=watch_ownership, name='ferry-owner-watch', daemon=True)
            guardian.start()
        else:
            mine = service.state.claim()
            service.standby = not mine
            if mine:
                recover()
                service.standby = False
        if webhook or not mine:
            thread = threading.Thread(target=work, daemon=True, name="ferry-worker")
            thread.start()
            worker = thread
        def expire_runs():
            while not stop.wait(1):
                persistence = getattr(service.state, "persistence", None)
                if service.standby or (persistence and not persistence.ready()):
                    continue
                try:
                    service.recover_drift()
                except Exception:
                    log.error("drift recovery unavailable")
                if service.runs:
                    try:
                        service.runs.expire()
                    except Exception:
                        log.error('run lease cleanup unavailable')
        start(expire_runs, name="ferry-leases")
        httpd = BoundedHTTPServer((host, port), make_handler(service), service.settings.max_connections)
        if (service.settings.audit_db or service.settings.audit_url) and service.settings.audit_port:
            audit_httpd = BoundedHTTPServer((host, service.settings.audit_port), make_audit_handler(service),
                                            service.settings.max_connections)
            start(audit_httpd.serve_forever, name="ferry-audit")
            log.info("ferry audit pages on %s:%s", host, service.settings.audit_port)
        log.info("ferry service for %s listening on %s:%s", service.settings.repo, host, port)
        if webhook and not service.audit and not service.settings.audit_url:  # #198
            log.info("no live view: set FERRY_AUDIT_DB and FERRY_AUDIT_URL to link every plan and apply to a page "
                     "that shows it from the queue to its record")
        if not stop.is_set():  # a SIGTERM while starting
            httpd.serve_forever()
    finally:
        stop.set()
        persistence = getattr(service.state, "persistence", None)
        if worker is not None:
            join_service_thread(worker)
        if stopper is not None:
            join_service_thread(stopper)
        servers = [server for server in (httpd, audit_httpd) if server is not None]
        for server in servers:
            server.stop()
        for thread in background:
            join_service_thread(thread)
        for server in servers:
            server.finish_requests(STOP_REQUEST_SECONDS)
        if service.audit is not None:
            service.audit.store.close()
        service.state.release_claim()
        persistence = getattr(service.state, "persistence", None)
        if persistence and persistence.failure and not startup_errors:
            startup_errors.append(persistence.failure)
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
        tracing.shutdown()
        if persistence and persistence.failure and persistence.remote.confirmed_at is not None:
            ownership_failed(persistence)
            # A blocked log sink is bounded by the still-armed guardian, not by
            # synchronous emission or interpreter logging shutdown.
            ownership_log_done.wait()
        completed.set()
        if guardian is not None:
            guardian.join(timeout=1)
    if startup_errors:
        from .s3state import UnsafeStateBucket
        if isinstance(startup_errors[0], UnsafeStateBucket):
            raise startup_errors[0] from None
        persistence = getattr(service.state, "persistence", None)
        if persistence and persistence.failure and persistence.remote.confirmed_at is not None:
            raise SystemExit(1)
        raise RuntimeError("ferry couldn't start its work") from startup_errors[0]
