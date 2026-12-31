"""Run ansible-playbook and collect ferry_events results.

The Runner protocol is the seam for tests (FakeRunner) and for the executor (executor.py), which
runs ansible-playbook as a separate, unprivileged user that can't read the service's secrets.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Protocol

from . import tracing
from .results import RunResult, parse_file

PLUGIN_DIR = Path(__file__).parent / "ansible" / "callback_plugins"
PLAYBOOK_DIR = Path(__file__).parent / "ansible" / "playbooks"

# Set by job_credentials: the per-job credentials directory. For the runner only, never ansible's.
CREDS_DIR_ENV = "FERRY_CREDS_DIR"
# The service's own secrets, if given as environment variables: never inherited by ansible.
SERVICE_SECRET_ENV = ("FERRY_WEBHOOK_SECRET", "FERRY_GITLAB_TOKEN", "FERRY_GITHUB_TOKEN", "FERRY_GITHUB_APP_KEY",
                      "FERRY_S3_ACCESS_KEY_ID", "FERRY_S3_SECRET_KEY")


class RunNotStarted(RuntimeError):
    """The runner can prove that no ansible-playbook process was started."""

    cause = "not_started"


@dataclass
class RunRequest:
    playbook: str
    inventory: str
    limit: str | None = None
    check: bool = True
    diff: bool = True
    extra_vars_file: str | None = None
    extra_env: dict[str, str] = field(default_factory=dict)
    tags: str | None = None
    skip_tags: str | None = None
    latest_start: float | None = None  # same-host suspend-aware clock; never passed to Ansible
    list_hosts: bool = False


def check_latest_start(latest_start):
    """Reject a suspended/queued dispatch immediately before Popen, not at receipt time."""
    if latest_start is not None:
        import math
        from .s3state import continuous_clock
        if not isinstance(latest_start, (int, float)) or not math.isfinite(latest_start):
            raise RunNotStarted("invalid latest start time")
        if continuous_clock()() >= latest_start:
            raise RunNotStarted("apply start receipt expired; nothing started")


class EventTail:
    """Follows a ferry_events file while ansible writes it (#156): each complete JSON line, in order, to
    `on_line` (from this tail's own thread). `stop()` reads what is left and joins."""

    def __init__(self, path: str | Path, on_line: Callable[[str], None], interval: float = 0.2):
        self.path = Path(path)
        self.on_line = on_line
        self.interval = interval
        self._stop = threading.Event()
        self._pos = 0
        self._buf = b""
        self._thread = threading.Thread(target=self._loop, daemon=True, name="ferry-events-tail")

    def start(self) -> "EventTail":
        self._thread.start()
        return self

    def _read(self) -> None:
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self._pos)
                data = fh.read(4 * 1024 * 1024)
        except FileNotFoundError:
            return
        if not data:
            return
        self._pos += len(data)
        self._buf += data
        *lines, self._buf = self._buf.split(b"\n")
        for line in lines:
            if line.strip():
                try:
                    self.on_line(line.decode("utf-8", "replace"))
                except Exception:  # noqa: BLE001 - a consumer error never stops the run
                    pass

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self._read()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        while True:  # whatever is left, in full
            before = self._pos
            self._read()
            if self._pos == before:
                break


def feed_line(on_event: "Callable[[dict], None]", line: str) -> None:
    try:
        ev = json.loads(line)
    except ValueError:
        return
    if isinstance(ev, dict):
        on_event(ev)


class CompletionEvidence(EventTail):
    """Keep task-start evidence even if the callback file is later lost or shortened."""

    def __init__(self, path, on_line=None):
        self.task_started = False
        self.forward = on_line
        super().__init__(path, self._line)
        # An empty intact file distinguishes a pre-task parse error from a missing file.
        self.path.write_bytes(b"")
        self.initial_file = self._fingerprint()

    def _fingerprint(self):
        stat = self.path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def _line(self, line):
        def remember(event):
            if event.get("type") in ("task", "result"):
                self.task_started = True
        feed_line(remember, line)
        if self.forward is not None:
            self.forward(line)

    def ended(self):
        """Only callback completion, not evidence that remote hosts are quiet."""
        try:
            data = self.path.read_bytes()
            unchanged = self._fingerprint() == self.initial_file
            if data and not data.endswith(b"\n"):
                return False
            events = [json.loads(line) for line in data.splitlines() if line.strip()]
        except (OSError, ValueError):
            return False
        if any(not isinstance(event, dict) for event in events):
            return False
        # An untouched empty file proves no callback wrote a task, even before the first tail poll.
        # Once any evidence changed, only the final stats establish a complete callback stream.
        if not events:
            return unchanged and not self.task_started
        return events[-1].get("type") == "stats"


class Runner(Protocol):
    def run(self, req: RunRequest) -> RunResult: ...


def ferry_ansible_env(base: dict[str, str], events_file: str) -> dict[str, str]:
    """The settings ferry needs in every run: its events callback, no colour, no retry files."""
    enabled = [c for c in base.get("ANSIBLE_CALLBACKS_ENABLED", "").split(",") if c]
    return {
        "FERRY_EVENTS_FILE": events_file,
        # The host fact a guard sets to defer a host (#154); the callback reports only this fact.
        "FERRY_DEFER_FACT": base.get("FERRY_DEFER_FACT") or "ferry_defer",
        "ANSIBLE_CALLBACK_PLUGINS": os.pathsep.join(
            p for p in [str(PLUGIN_DIR), base.get("ANSIBLE_CALLBACK_PLUGINS", "")] if p),
        "ANSIBLE_CALLBACKS_ENABLED": ",".join(enabled + ["ferry_events"]),
        "ANSIBLE_NOCOLOR": "1",
        "ANSIBLE_RETRY_FILES_ENABLED": "0",
    }


class AnsibleRunner:
    """Runs ansible-playbook as a child of this process: same user, same files. Fine for the CI
    driver and for a service without secrets worth separating; the service otherwise uses
    executor.ExecutorRunner."""

    def __init__(self, repo_dir: str | Path, busy_marker: str, ansible_playbook: str = "ansible-playbook",
                 env: dict[str, str] | None = None, timeout: float | None = None,
                 echo: "Callable[[str], str | None] | None" = None, inherit_env: bool = True):
        self.inherit_env = inherit_env
        self.repo_dir = Path(repo_dir)
        self.busy_marker = busy_marker
        self.bin = ansible_playbook
        # Per-job environment (the service's SSH certificate, OpenBao token, vault password file).
        self.env = dict(env or {})
        # Kill the run after this many seconds (None: no limit). In the service a hung host would
        # otherwise block the single worker, and a run past the certificate's TTL fails halfway.
        self.timeout = timeout
        # Applied to each output line before it's echoed (the service passes its redactor: there the
        # echo goes to the service log, not a CI job log).
        self.echo = echo
        # #156: called with each ferry_events event as ansible writes it (the live run view), or None.
        self.on_event: "Callable[[dict], None] | None" = None

    def args(self, req: RunRequest) -> list[str]:
        cmd = ["-i", req.inventory, req.playbook]
        if req.limit:
            cmd += ["--limit", req.limit]
        for flag, value in (("--tags", req.tags), ("--skip-tags", req.skip_tags)):
            if value is not None:
                cmd += [flag, value]
        if req.list_hosts:
            cmd.append("--list-hosts")
        if req.check:
            cmd.append("--check")
        if req.diff:
            cmd.append("--diff")
        if req.extra_vars_file:
            cmd += ["-e", f"@{req.extra_vars_file}"]
        return cmd

    def command(self, req: RunRequest) -> list[str]:
        return [self.bin, *self.args(req)]

    def job_env(self, req: RunRequest) -> dict[str, str]:
        """The job's own variables: credentials and request extras, without the runner-only ones."""
        env = {**self.env, **req.extra_env}
        env.pop(CREDS_DIR_ENV, None)
        env.pop("FERRY_CERTIFICATE_EXPIRES_AT", None)  # controller diagnostics, not a playbook input
        return env

    # The whole output is kept for the audit record (#152); past this many characters the rest is
    # dropped with a note (memory bound for a runaway play, far above any real run).
    MAX_LOG_CHARS = 64 * 1024 * 1024

    def _collect(self, lines: Iterable[str], tail: list[str], full: list[str] | None = None) -> None:
        size = 0
        for line in lines:
            shown = self.echo(line) if self.echo else line
            print(shown or "", end="", flush=True)  # the human log stays in the CI job output
            if full is not None:
                if size + len(line) <= self.MAX_LOG_CHARS:
                    full.append(line)
                elif size <= self.MAX_LOG_CHARS:
                    full.append(f"\nferry: output past {self.MAX_LOG_CHARS} characters not kept\n")
                size += len(line)
            tail.append(line)
            if len(tail) > 40:
                tail.pop(0)

    def run(self, req: RunRequest) -> RunResult:
        try:
            temporary = tempfile.TemporaryDirectory(prefix="ferry-")
        except OSError as error:
            raise RunNotStarted(str(error)) from error
        with temporary as tmp:
            try:
                events = Path(tmp) / "events.jsonl"
                env = {k: v for k, v in os.environ.items() if k not in SERVICE_SECRET_ENV} if self.inherit_env else {}
                env.update(ferry_ansible_env(env, str(events)))
                env.update(self.job_env(req))
                on_event = self.on_event
                evidence = CompletionEvidence(events, lambda line: feed_line(on_event, line) if on_event else None)
            except OSError as error:
                # Every operation above precedes Popen; no task can have been dispatched.
                raise RunNotStarted(str(error)) from error
            try:
                check_latest_start(req.latest_start)
                proc = subprocess.Popen(
                    self.command(req), cwd=self.repo_dir, env=env, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, text=True,
                    start_new_session=True,  # its own group, so a timeout kills ssh children too
                )
            except OSError as e:
                raise RunNotStarted(str(e)) from e
            timed_out = threading.Event()

            def kill():
                timed_out.set()
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

            timer = threading.Timer(self.timeout, kill) if self.timeout else None
            if timer:
                timer.daemon = True
                timer.start()
            tail: list[str] = []
            full: list[str] = []
            assert proc.stdout is not None
            follow = evidence.start()
            try:
                self._collect(proc.stdout, tail, full)
                rc = proc.wait()
            finally:
                if timer:
                    timer.cancel()
                if follow:
                    follow.stop()
            if timed_out.is_set():
                tail.append(f"\nferry: killed after {self.timeout:.0f}s (job timeout)\n")
                full.append(tail[-1])
                rc = rc if rc else -signal.SIGKILL
            with tracing.span("ferry.results.parse"):
                result = parse_file(events, self.busy_marker, rc=rc, log_tail="".join(tail), log="".join(full))
                result.timed_out = timed_out.is_set()
                result.ended = rc >= 0 and not result.timed_out and evidence.ended()
                return result
