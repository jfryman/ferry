"""The engine: plan, apply, drift, unlock. No CI or HTTP knowledge in here.

Drivers (ferry.cli for GitLab CI, ferry.webhook for a future service) build an Engine from a
Config, a VCSBackend, a LockStore and a Runner, then call one method.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import tempfile
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path

from . import (extra_vars as variables, limits as limits_mod, policy, render, report as report_mod, scope as scope_mod,
               tracing, why as why_mod)
from .config import Config
from .locks import LockStore, new_lock
from .results import HostResult, RunResult
from .runner import PLAYBOOK_DIR, RunNotStarted, RunRequest, Runner
from .sanitize import Redactor
from .vcs.base import VCSBackend, is_not_found
from .why import OTHER, Why

log = logging.getLogger(__name__)


# The code hosts' merge states with a cause of their own (why.py); the last four say that it isn't worked out yet.
MERGE_STATES = {"behind": "not_up_to_date", "need_rebase": "not_up_to_date",
                "unknown": OTHER, "unchecked": OTHER, "checking": OTHER, "preparing": OTHER}


@dataclass
class Outcome:
    ok: bool
    action: str
    reasons: list[str] = field(default_factory=list)
    run: RunResult | None = None
    note_body: str = ""
    extra: dict = field(default_factory=dict)
    # #158: what the run was expected to change (report.Expectation as a dict of name lists), kept
    # for a later catch-up of its deferred hosts.
    expect: dict | None = None


def _SAFE_URL(url: str) -> bool:
    """A report URL from the code host, safe inside a markdown link."""
    import re
    return bool(re.fullmatch(r"(https://|/)[A-Za-z0-9._~:/?#@!$&'*+,;=%-]{1,2000}", url)) and "(" not in url \
        and ")" not in url


def inline_reason(reason) -> str:
    from .render import inline
    return inline(str(reason))[:80]


# What ansible-playbook prints when the --limit leaves no host in the inventory (ansible-core 2.x).
NO_HOSTS_MARK = "leaves us with no hosts to target"


class Engine:
    def __init__(
        self,
        cfg: Config,
        repo_dir: str | Path,
        runner: Runner,
        vcs: VCSBackend | None = None,
        locks: LockStore | None = None,
        redactor: Redactor | None = None,
        clock=time.time,
        job_url: str = "",
        apply_how: str | None = None,
        default_branch: str | None = None,
        marker_key: bytes | None = None,
        pushers=None,
        config_from_default_branch: bool = False,
        audit=None,
        live=None,
        stamp=None,
        apply_guard=None,
        apply_context=None,
        plan_guard=None,
        plan_observer=None,
        start_guard=None,
        finish_guard=None,
    ):
        self.cfg = cfg
        self.repo = Path(repo_dir)
        self.runner = runner
        self.vcs = vcs
        self.locks = locks
        self.red = redactor or Redactor(
            cfg.redact.patterns, cfg.redact.env_vars, cfg.redact.sensitive_paths
        )
        self.clock = clock
        self.job_url = job_url
        # How a person triggers an apply, for the plan comment (a CI job on GitLab, a comment on GitHub).
        self.apply_how = apply_how
        # The repo's default branch: PRs are handled only into it or cfg.base_branches. None (a CI
        # driver that doesn't know it) skips the check.
        self.default_branch = default_branch
        # Signs the plan/apply markers (the service's own key); None: markers are only anchored.
        self.marker_key = marker_key
        # Users the driver saw push to a PR (webhook senders), on top of what the code host lists.
        self.pushers = pushers or (lambda cr_id: set())
        # `cfg` is the default branch's ferry.yaml and `repo_dir` the change's head (ferry serve): a
        # head ferry.yaml that differs only in display settings (`report`) then doesn't widen scope.
        self.config_from_default_branch = config_from_default_branch
        # #152: where plans and applies are recorded as permanent audit pages (audit.AuditSink), or None.
        self.audit = audit
        # #156: starts a run's live page (service.JobLive: `begin(**kw) -> live.LiveRun`), or None. Only
        # with an audit sink: the live page becomes the run's audit record.
        self.live = live
        # #194: `stamp(inventory, ok) -> dict`, what the driver adds to a result's signed marker to know
        # it again after a restart (the job it belongs to), or None.
        self.stamp = stamp
        self.apply_guard = apply_guard
        self.apply_context = apply_context
        self.plan_guard = plan_guard
        self.plan_observer = plan_observer
        self.start_guard = start_guard
        self.finish_guard = finish_guard

    # ---- helpers -------------------------------------------------------------------------------

    def scope_for(self, files: list[str], inventory: str | None = None,
                  playbook: str | None = None) -> scope_mod.Scope:
        """`playbook` is a project name; None selects the first project or legacy default."""
        inv = self.cfg.inventory(inventory)
        sc = scope_mod.compute(
            self.repo, files, inv.path, self.cfg.playbook_path(playbook), self.cfg.scope.ignore, self.cfg.scope.roles_dir,
            inert=self._inert_files(files), playbooks=[p.path for p in self.cfg.projects()],
        )
        if self.cfg.scope_all(playbook) and not sc.empty:
            # Execution widens; expectation fields still describe only changed files.
            sc.everything, sc.narrow = True, ["all"]
            sc.patterns.clear()
            sc.reasons.append(("ferry.yaml", "scope: all includes every host of this project's plays"))
        return sc

    def project_reach(self, files: list[str], inventory: str, playbook: str | None):
        return scope_mod.project_reach(
            self.repo, files, self.cfg.inventory(inventory).path, self.cfg.playbook_path(playbook),
            self.cfg.scope.ignore, self.runner, self.cfg.scope.roles_dir, self._inert_files(files),
            [p.path for p in self.cfg.projects()],
        )

    @staticmethod
    def _scope_files(files: list[str]) -> str:
        return hashlib.sha256(json.dumps(sorted(set(files))).encode()).hexdigest()

    def scope_all_limit_reason(self, playbook: str | None) -> str | None:
        if self.cfg.scope_all(playbook):
            # Validated project names are safe inside code spans and commands.
            name = self.cfg.select_playbook(playbook)
            return Why("bad_request", f"Project `{name}` uses `scope: all`, so this request cannot use `--limit`. "
                       f"Plan it without a limit: `/ferry plan -p {name}`. To limit a different project, name it "
                       "explicitly: `/ferry plan -p NAME --limit PATTERN`.")
        return None

    @staticmethod
    def _narrow_all_plan(plan: dict) -> bool:
        return (plan.get("scope_mode") != "all" or any(k in plan for k in ("user_limit", "run_limit", "apply_limit"))
                or not plan.get("noop") and plan.get("limit") is not None)

    @staticmethod
    def _uncovered(plan: dict) -> str | None:
        """Why a plan of a `scope: all` project doesn't stand for all its hosts, or None. Such a plan can be applied, but
        it opens no gate: a task filter leaves out whole hosts without a sign. A plan of no host leaves nothing out."""
        if plan.get("noop"):
            return None
        if any(key in plan for key in ("tags", "skip_tags")):
            return "planned with a task filter: plan and apply it without --tags or --skip-tags"
        coverage = plan.get("coverage")
        if not isinstance(coverage, dict) or type(coverage.get("hosts")) is not int:
            return "ferry can't tell which hosts the plan covered: plan again"
        if coverage.get("filtered") is not False:
            return "planned with a task filter from ansible.cfg or the environment ([tags] run or skip)"
        return None

    def nothing_left_to_apply(self, plan: dict | None, sha: str, inventory: str, identity: str | None,
                          config: str | None = None) -> bool:
        """nothing_to_apply() for one project. For `scope: all`, no result isn't "no host": a play can end early in check
        mode only. So there it takes proof that no play had a host, or an unchanged result from every one of them."""
        auto = self.cfg.apply_for(inventory).auto_pass_unchanged
        if not nothing_to_apply(plan, sha, config or self.cfg.digest(), auto):
            return False
        if not self.cfg.scope_all(identity) or plan.get("noop"):
            return True
        if self._uncovered(plan):
            return False
        targets = plan["coverage"]["hosts"]
        return targets == 0 or auto and unchanged(plan) and plan["counts"]["hosts"] >= targets

    CONFIG_FILE = "ferry.yaml"

    def _inert_files(self, files: list[str]) -> dict[str, str]:
        """Changed files that change nothing on any host, with the reason (#150). Today: a ferry.yaml
        whose only differences from the default branch's are display settings (`report`), judged on
        the parsed config (Config.digest() leaves `report` out). Only when `cfg` is the default
        branch's and the repo is the change's head; a head ferry.yaml that doesn't load, or any other
        difference, keeps the usual "everything" scope."""
        if not self.config_from_default_branch or self.CONFIG_FILE not in files:
            return {}
        from . import config as config_mod
        try:
            head = config_mod.load(self.repo / self.CONFIG_FILE)
        except Exception:  # noqa: BLE001 - unparseable: let scope treat it as any other change
            return {}
        if (self.repo / self.CONFIG_FILE).is_file() and head.digest() == self.cfg.digest():
            return {self.CONFIG_FILE: "only display settings (report) changed"}
        return {}

    def _apply_how(self) -> dict:
        return {"apply_how": self.apply_how} if self.apply_how else {}

    def _live_begin(self, action: str, cr_id, inventory: str, sha: str, user: str, run_limit, expect: dict | None,
                    plan_run: str | None = None, catchup_of: str | None = None):
        """#156: a run id and a live page for the run about to start, or None (no audit sink, or it
        couldn't start: the run goes on and is recorded as before)."""
        if self.live is None or self.audit is None:
            return None
        try:
            return self.live.begin(action=action, change=cr_id, inventory=inventory, sha=sha, user=user,
                                   scope=run_limit if isinstance(run_limit, str) and run_limit else "all",
                                   expect=expect, red=self.red, busy_marker=self.cfg.guard.busy_marker,
                                   classes=list(self.cfg.report.classes), plan_run=plan_run, catchup_of=catchup_of)
        except Exception as e:  # noqa: BLE001 - a live page never stops a run
            log.warning("live page for %s %s not started: %s", action, inventory, type(e).__name__)
            return None

    def _run(self, req: RunRequest, live, execution=None, extra_vars=None) -> RunResult:
        """runner.run, feeding the live page as ansible writes its events (#156)."""
        if self.start_guard is not None:
            self.start_guard(req, execution)
        streams = live is not None and hasattr(self.runner, "on_event")
        if streams:
            self.runner.on_event = live.feed
        try:
            with variables.data_file(extra_vars) as filename:
                if filename is not None:
                    req.extra_vars_file = filename
                run = tracing.run(self.runner, req, redact=self.red.text)
        finally:
            if streams:
                self.runner.on_event = None
        if live is not None and live.events_in == 0:
            for ev in run.events or []:  # a runner that doesn't stream (an older executor): all at once
                live.feed(ev)
        if self.finish_guard is not None:
            self.finish_guard(req, run, execution)
        return run

    @staticmethod
    def _live_close(live, word: str = "Ended", reason: str = "") -> None:
        """A live page whose run ends without a record (nothing to plan, an error) says so."""
        if live is not None and live.ended is None:
            try:
                live.end(word, reason)
            except Exception:  # noqa: BLE001
                log.exception("live page not closed")

    def _expect_of(self, cr, sc) -> dict:
        explicit = report_mod.parse_expect(getattr(cr, "description", "") or "") if cr is not None else None
        return report_mod.expect_dict(report_mod.expectation(sc, explicit)) | ({"groups": ["all"]} if sc is None and
                                                                                 explicit is None else {})

    def _stamp(self, meta: dict, ok: bool) -> None:
        if self.stamp is not None:
            meta.update(self.stamp(meta["inventory"], ok))
            if "end" in meta and meta.get("unsaved") is not None:
                meta["end"] = "error"

    def _post(self, cr_id: int, body: str) -> None:
        if self.vcs is not None:
            with tracing.span("ferry.comment", {"ferry.comment.chars": len(body)}):
                self.vcs.post_note(cr_id, body)

    def _report(self, action: str, cr, inventory: str, sha: str, sc, run: RunResult,
                user: str = "", meta: dict | None = None, cr_id: int | None = None, live=None) -> dict:
        """The change-first report (#146) and, when the backend can publish one, the full report next
        to the comment. Returns render kwargs: rep, report_link, budget. Publishing is best effort: a
        failure keeps the details in the comment (up to max_comment_chars) and says why.
        #152: with an audit sink, the run is first stored as a permanent audit page; the comment links
        it and `meta` (the signed marker) records its id and sha256."""
        explicit = report_mod.parse_expect(getattr(cr, "description", "") or "") if cr is not None else None
        rep = report_mod.build(run, sc, self.cfg.report.classes, self.red, explicit)
        out = {"rep": rep, "report_link": "", "budget": self.cfg.max_comment_chars}
        if self.audit is not None:
            audit_link = self._audit(action, cr, cr_id, inventory, sha, sc, run, rep, user, meta or {}, live)
            if audit_link:
                out["audit_link"] = audit_link
                out["budget"] = min(self.cfg.report.comment_chars, self.cfg.max_comment_chars)
        publish = getattr(self.vcs, "publish_report", None)
        if cr is None or not self.cfg.report.publish or not callable(publish):
            return out
        name = f"ferry {action} ({inventory})"
        title = report_mod.verdict(rep, action).replace("**", "")
        heading = f"ferry {action}: {inventory} @ {sha[:8]}"
        try:
            with tracing.span("ferry.report", {"ferry.inventory": inventory}):
                url = publish(cr.id, sha, name, title,
                              lambda plain: report_mod.full(rep, heading, self.red, sc, plain=plain, action=action))
        except Exception as e:  # noqa: BLE001 - the comment must still go out
            reason = getattr(e, "status", None) or type(e).__name__
            out["report_link"] = f"_not published ({inline_reason(reason)}); details are in this comment_"
            return out
        if isinstance(url, str) and _SAFE_URL(url):
            out["report_link"] = f"[{name}]({url})"
            out["budget"] = min(self.cfg.report.comment_chars, self.cfg.max_comment_chars)
        return out

    def _audit(self, action: str, cr, cr_id, inventory: str, sha: str, sc, run: RunResult, rep, user: str,
               meta: dict, live=None) -> str:
        """Store the run's audit record (#152). Returns the comment's link text, or a note on failure:
        the comment still goes out, and says the record is missing. #156: the record takes the live
        page's run id, and the live page seals into it."""
        from . import __version__
        from . import audit as audit_mod
        rid = meta.pop("_audit_id", None) or (live.id if live is not None else audit_mod.new_run_id(self.clock()))
        execution_job = meta.pop("_execution_job", meta.get("job"))
        heading = f"ferry {action}: {inventory} @ {sha[:8]}"
        kind = "plan" if action.endswith("plan") or action == "drift" else "apply"  # "catch-up plan" reads as a plan (#154)
        try:
            with tracing.span("ferry.audit", {"ferry.inventory": inventory}):
                record = audit_mod.build_record(
                    run_id=rid, action=action, repo=self.audit.repo,
                    change=cr.id if cr is not None else cr_id, sha=sha, inventory=inventory, user=user,
                    at=float(meta.get("at") or self.clock()),
                    result={"verdict": ("Drift checked" if meta.get("ok") else "Drift check failed") if action == "drift"
                            else report_mod.verdict(rep, kind),
                            "clean": meta.get("ok", run.clean) if action == "drift" else run.clean, "counts": run.counts(),
                            "ended": run.ended_by_itself, "killed_at_limit": run.timed_out},
                    rollup=report_mod.full(rep, heading, self.red, sc, plain=True, action=kind),
                    run=run, red=self.red, limit=meta.get("user_limit"),
                    run_limit=meta.get("run_limit") or meta.get("limit"),
                    tags=meta.get("tags"), skip_tags=meta.get("skip_tags"), playbook=meta.get("playbook"),
                    trace_id=tracing.trace_id(),
                    version=__version__, job_url=self.job_url,
                    change_url=getattr(cr, "web_url", "") if cr is not None else "",
                    catchup_of=meta.get("catchup_of"))
                record["execution"] = {key: meta.get(key) for key in ("run_id", "job", "inventory", "sha")}
                record["execution"].update(inventory=inventory, sha=sha, job=execution_job)
                record["deferred"] = run.deferred
                if "extra_vars" in meta:
                    record["extra_vars"] = self.red.text(variables.typed(meta["extra_vars"]))
                receipt = self.audit.put(record)
                rid, digest = receipt
        except Exception as e:  # noqa: BLE001 - the comment must still go out
            log.warning("audit record for %s %s @ %s not stored: %s", action, inventory, sha[:8], type(e).__name__)
            self._live_close(live, "Not recorded", f"the record couldn't be stored ({type(e).__name__})")
            return f"_not recorded ({inline_reason(type(e).__name__)})_"
        meta["audit"] = {"id": rid, "sha256": digest}
        pending = getattr(receipt, "stored", True) is False
        if pending:
            meta["audit"]["stored"] = False
        url = self.audit.url(rid)
        if live is not None:
            try:
                live.seal(digest, report_mod.verdict(rep, kind), url,
                          {"classes": dict(rep.classes)})
            except Exception:  # noqa: BLE001
                log.exception("live page not sealed")
        link = f"[{url}]({url})" if _SAFE_URL(url) else f"`{rid}`"
        return link + (" — the audit record is not stored yet" if pending else "")

    def _refuse(self, action: str, cr_id: int, inventory: str, sha: str, reasons: list[str]) -> Outcome:
        body = render.refusal_comment(action, inventory, sha, reasons, self.red)
        self._post(cr_id, body)
        return Outcome(False, action, reasons, note_body=body)

    def base_reason(self, cr) -> str | None:
        """Why ferry doesn't handle a PR into this base branch, or None if it does."""
        if self.default_branch is None:
            return None
        allowed = [self.default_branch] + [b for b in self.cfg.base_branches if b != self.default_branch]
        if cr.target_branch in allowed:
            return None
        names = ", ".join(f"`{b}`" for b in allowed)
        return Why("wrong_base", f"this MR targets `{cr.target_branch}`; ferry only handles MRs into {names} "
                   "(the default branch, plus `base_branches` in the default branch's ferry.yaml)")

    def divergence(self, cr) -> tuple[int | None, str | None]:
        """(commits behind the base, reason to refuse apply). Unknown counts refuse: fail closed."""
        if not self.cfg.apply.require_up_to_date:
            return 0, None
        try:
            behind = self.vcs.behind_by(cr)
        except Exception as e:
            status = getattr(e, "status", None)
            return None, Why("code_host_failed",
                             f"ferry couldn't tell whether this MR is up to date with `{cr.target_branch}` "
                             f"({type(e).__name__}" + (f", HTTP {status}" if status else "") + "); try again")
        if behind > 0:
            return behind, Why("not_up_to_date",
                               f"this MR is {behind} commit(s) behind `{cr.target_branch}`: rebase or merge "
                               f"`{cr.target_branch}` into it, then re-run the plan (applying it would put back "
                               "what those commits changed)")
        return 0, None

    def _lock_conflict(self, inventory: str, cr_id: int, sha: str, user: str) -> str | None:
        """Take (or confirm) the inventory lock for cr_id. Returns a reason string on conflict."""
        if self.locks is None:
            return None
        with tracing.span("ferry.lock", {"ferry.inventory": inventory}) as sp:
            reason = self._take_lock(inventory, cr_id, sha, user)
            sp.set_attribute("ferry.lock.conflict", reason is not None)
            return None if reason is None else Why("inventory_locked", reason)

    def _take_lock(self, inventory: str, cr_id: int, sha: str, user: str) -> str | None:
        if self.locks is None:
            return None
        lock = new_lock(inventory, cr_id, sha, user)
        held = self.locks.try_acquire(lock)
        if held is None or held.holder == cr_id:
            return None
        # Stale if the holder MR isn't open any more: take it over. Only a definite answer counts:
        # closed/merged, or a 404/410 for a deleted one. Any other error (timeout, 5xx, rate limit,
        # expired token) keeps the holder's lock: the lock is what stops two changes interleaving.
        stale = False
        if isinstance(held.holder, str):
            # Operator runs' holders carry a name and identity subject: keep them out of code-host
            # comments (#57). The full holder stays in the lock table and /jobs.
            who = held.holder.split(' ', 1)[0]
            what = "an operator run" if who.startswith("run:") else "a scheduled job"
            return f"inventory `{inventory}` is locked by {what} (`{who}`)"
        if held.holder and self.vcs is not None:
            try:
                stale = not self.vcs.get_change_request(held.holder).open
            except Exception as e:
                if not is_not_found(e):
                    status = getattr(e, "status", None)
                    return (f"inventory `{inventory}` is locked by !{held.holder}, and ferry couldn't check "
                            f"whether !{held.holder} is still open ({type(e).__name__}"
                            + (f", HTTP {status}" if status else "") + "); try again")
                stale = True
        if stale:
            self.locks.release(inventory, held.holder)
            if self.locks.try_acquire(lock) is None:
                return None
        return f"inventory `{inventory}` is locked by !{held.holder} (since {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(held.since))}); merge or close it first"

    def reaches_hosts(self, cr_id: int, inventory: str,
                      files: list[str] | None = None, playbook: str | None = None) -> tuple[bool, tuple | None]:
        """#123: whether a plan of cr_id could reach a host in `inventory`, so needs its lock; and the
        resolution done to tell, as (patterns, hosts) for `plan(resolved=...)`. Uses `self.runner`
        only for play host patterns (#120). When it can't tell, it says yes: the lock is the safe side."""
        assert self.vcs is not None
        inv = self.cfg.inventory(inventory)
        files = self.vcs.changed_files(cr_id) if files is None else files
        sc = self.scope_for(files, inv.name, playbook)
        if sc.empty:
            return False, None
        if self.cfg.scope_all(playbook):
            reach = self.project_reach(files, inv.name, playbook)
            return reach.reaches, (("scope:all", self._scope_files(files)), reach)
        if sc.everything and sc.narrow:
            hosts = limits_mod.resolve_hosts(self.runner, inv.path, sc.narrow)
            return hosts != [], (tuple(sc.narrow), hosts)
        return True, None

    def latest_plan(self, cr_id: int, inventory: str, playbook: str | None = None) -> dict | None:
        """Newest plan marker posted by ferry's own account (markers from anyone else are ignored),
        or None if there is none, or a `/ferry unlock` came after it (#30)."""
        kind, data = self._latest_plan_or_unlock(cr_id, inventory, playbook)
        return data if kind == "plan" else None

    def _latest_plan_or_unlock(self, cr_id: int, inventory: str, playbook: str | None = None) -> tuple[str | None, dict | None]:
        assert self.vcs is not None
        bot = self.vcs.bot_username()
        latest: tuple[str | None, dict | None] = (None, None)
        for note in self.vcs.list_notes(cr_id):
            if note.author != bot:
                continue
            found = render.trusted_marker(note.body, self.marker_key)
            if found and found[0] in ("plan", "unlock") and found[1].get("inventory") == inventory:
                if found[0] == "unlock" or self._plan_identity(found[1]) == self.cfg.select_playbook(playbook):
                    latest = found
        return latest

    def _plan_identity(self, plan: dict) -> str | None:
        # Pre-project markers without an identity belong only to the default project.
        return plan["playbook"] if "playbook" in plan else self.cfg.select_playbook(None)

    @staticmethod
    def _plan_digest(plan: dict) -> str:
        payload = {key: value for key, value in plan.items() if key != "mac"}
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def _has_applied(self, cr_id: int, inventory: str) -> bool:
        """Any attempted apply may have changed hosts; keep its inventory lock until close/unlock."""
        bot = self.vcs.bot_username()
        for note in self.vcs.list_notes(cr_id):
            if note.author == bot:
                marker = render.trusted_marker(note.body, self.marker_key)
                if marker and marker[0] in ("apply", "apply_start") and marker[1].get("inventory") == inventory:
                    return True
        return False

    def project_targets(self, cr_id: int, inventory: str, playbook: str | None = None,
                        autoplan: bool = False, files: list[str] | None = None) -> list[str | None]:
        if not self.cfg.playbooks:
            return [self.cfg.select_playbook(playbook)]
        projects = self.cfg.projects(inventory)
        if playbook is not None:
            identity = self.cfg.select_playbook(playbook)
            if identity not in [p.name for p in projects]:
                raise ValueError("that playbook does not run on this inventory")
            return [identity]
        files = self.vcs.changed_files(cr_id) if files is None else files
        return [p.name for p in projects if (not autoplan or p.autoplan)
                and not self.scope_for(files, inventory, p.name).empty]

    def project_apply_targets(self, cr_id: int, sha: str, inventory: str,
                              files: list[str] | None = None) -> list[str | None]:
        """Automatic projects require plans; manual projects opt in with a trusted head plan.

        Selection does not validate applicability: the batch prechecks still enforce configuration,
        approval, scope, lock and plan freshness gates before any credentials or runs.
        """
        affected = self.project_targets(cr_id, inventory, files=files)
        if not self.cfg.playbooks:
            return affected
        targets = []
        for project in self.cfg.projects(inventory):
            if project.name not in affected:
                continue
            plan = self.latest_plan(cr_id, inventory, project.name) if not project.autoplan else None
            if project.autoplan or (plan and plan.get("sha") == sha):
                targets.append(project.name)
        return targets

    def project_gate(self, cr_id: int, sha: str, inventory: str,
                     files: list[str] | None = None) -> tuple[bool, list[str]]:
        """Inventory success is the intersection of all affected projects, never the last result."""
        missing = []
        bot = self.vcs.bot_username()
        markers = []
        batches = set()
        for note in self.vcs.list_notes(cr_id):
            marker = render.trusted_marker(note.body, self.marker_key) if note.author == bot else None
            if marker:
                kind, meta = marker
                job = meta.get("job")
                if kind == "project_batch":
                    batches.add(job)
                elif kind == "apply" and meta.get("projects") and job and job not in batches:
                    # A result repeats the selection so deletion of the separate batch comment
                    # cannot revive an older sibling success. Insert its start only once, before
                    # this batch's first remaining result, never before each sibling result.
                    batches.add(job)
                    markers.append(("project_batch", {**meta, "action": "apply"}))
            if marker and (marker[1].get("inventory") == inventory or
                           marker[0] == "project_batch" and any(
                               item.get("inventory") == inventory for item in marker[1].get("projects", [])
                               if isinstance(item, dict))):
                markers.append(marker)
        affected = self.project_targets(cr_id, inventory, files=files)
        for project in self.cfg.projects(inventory):
            identity = project.name
            owed, variable_owed, plans = False, False, {}
            for kind, data in markers:
                if self._plan_identity(data) != identity:
                    continue
                if kind == "plan":
                    plans[self._plan_digest(data)] = data
                    if "extra_vars" in data:
                        variable_owed = True
                    # user_limit is an explicit selector; limit alone is change-derived scope.
                    full = not any(key in data for key in ("user_limit", "tags", "skip_tags", "extra_vars"))
                    if (full and not data.get("deferred") and data.get("sha") and data.get("config")
                            and self.nothing_left_to_apply(data, data["sha"], inventory, identity, data["config"])):
                        owed = False
                        variable_owed = False
                elif kind == "apply_start" and "extra_vars" in data:
                    variable_owed = True
                elif kind == "apply":
                    if "extra_vars" in data:
                        variable_owed = True
                    if data.get("skipped_deferred") or data.get("deferred"):
                        owed = True
                    else:
                        applied_plan = plans.get(data.get("plan_digest"))
                        if (data.get("ok") and data.get("unsaved") is None and applied_plan and not applied_plan.get("deferred")
                                and data.get("sha") == applied_plan.get("sha")
                                and data.get("config") == applied_plan.get("config")
                                and not any(key in applied_plan for key in ("user_limit", "tags", "skip_tags", "extra_vars"))
                                and (not self.cfg.scope_all(identity) or not self._uncovered(applied_plan)
                                     and data.get("coverage") == applied_plan.get("coverage"))):
                            owed = False
                            variable_owed = False
            if identity not in affected and not owed and not variable_owed:
                continue
            plan = self.latest_plan(cr_id, inventory, identity)
            done = self.nothing_left_to_apply(plan, sha, inventory, identity) and not (plan or {}).get("deferred")
            if plan and plan.get("sha") == sha and plan.get("config") == self.cfg.digest():
                for kind, data in markers:
                    if kind == "unlock" or (kind == "apply_start" and self._plan_identity(data) == identity):
                        done = False
                    elif kind == "project_batch" and data.get("action") == "apply" and any(
                            item == {"inventory": inventory, "playbook": identity}
                            for item in data.get("projects", []) if item not in data.get("completed_projects", [])):
                        done = False
                    elif kind == "plan" and self._plan_identity(data) == identity:
                        done = (data == plan and self.nothing_left_to_apply(plan, sha, inventory, identity)
                                and not plan.get("deferred"))
                    elif kind == "apply" and self._plan_identity(data) == identity:
                        done = bool(data.get("sha") == sha and data.get("ok") and data.get("unsaved") is None
                                    and data.get("plan_digest") == self._plan_digest(plan)
                                    and data.get("config") == plan.get("config")
                                    and not data.get("skipped_deferred") and not data.get("deferred")
                                    and "extra_vars" not in data and "extra_vars" not in plan)
            why = None
            if self.cfg.scope_all(identity) and plan:
                current_files = self.vcs.changed_files(cr_id) if files is None else files
                why = self._uncovered(plan)
                if (self._narrow_all_plan(plan) or plan.get("deferred")
                        or plan.get("scope_files") != self._scope_files(current_files)):
                    done = False
                results = [data for kind, data in markers if kind == "apply" and self._plan_identity(data) == identity
                           and data.get("plan_digest") == self._plan_digest(plan)]
                if why is None and done and results and not plan.get("noop") and results[-1].get("coverage") != plan["coverage"]:
                    why = "the apply didn't cover the same hosts as its plan: plan and apply again"
            if variable_owed:
                missing.append(f"extra variables used; plain plan and apply required: {identity or self.cfg.playbook}")
            elif owed:
                missing.append(f"{identity}: hosts were skipped: plan and apply it without --limit or --tags")
            elif why:
                missing.append(f"{identity}: {why}")
            elif not done:
                missing.append(identity or self.cfg.playbook)
        if self.vcs.get_change_request(cr_id).head_sha != sha:
            return False, ["head changed; re-plan the newest head"]
        return not missing, missing

    def project_plan_gate(self, cr_id: int, sha: str, inventory: str,
                          files: list[str] | None = None) -> tuple[bool, list[str]]:
        """Automatic projects need clean current plans; a failed current manual plan also counts."""
        missing = []
        for identity in self.project_targets(cr_id, inventory, files=files):
            project = next(p for p in self.cfg.projects(inventory) if p.name == identity)
            plan = self.latest_plan(cr_id, inventory, identity)
            if not project.autoplan and (not plan or plan.get("sha") != sha):
                continue
            if not (plan and plan.get("sha") == sha and plan.get("config") == variables.config_digest(
                    self.cfg.digest(), plan.get("extra_vars"))
                    and plan.get("clean") and (not self.cfg.scope_all(identity)
                                              or not self._uncovered(plan)
                                              and not self._narrow_all_plan(plan) and not plan.get("deferred")
                                              and plan.get("scope_files") == self._scope_files(
                                                  self.vcs.changed_files(cr_id) if files is None else files))):
                missing.append(identity)
        return not missing, missing

    def project_notices(self, cr_id: int, inventory: str, files: list[str]) -> list[str]:
        """Explain omissions without promoting change-side configuration into trusted projects."""
        scopes = [self.scope_for(files, inventory, p.name) for p in self.cfg.projects(inventory)]
        unused = [{name for name, reason in sc.reasons if "not used by any play" in reason} for sc in scopes]
        notices = [f"Not planned on {render.inline(inventory)}: {render.inline(name)}; "
                   "its role is not used by any listed project on this inventory."
                   for name in sorted(set.intersection(*unused))] if unused else []
        if self.config_from_default_branch:
            from . import config as config_mod
            try:
                head = config_mod.load(self.repo / self.CONFIG_FILE)
            except Exception:  # an invalid change-side config grants no project execution
                return notices
            trusted = {p.name for p in self.cfg.projects()}
            for project in head.projects():
                if project.name is not None and project.name not in trusted:
                    notices.append(f"Project {render.inline(project.name)} is not planned: it is absent from "
                                   "the default branch configuration. Merge its configuration before planning it.")
        return notices

    def release_unused_lock(self, cr_id: int, sha: str, inventory: str) -> None:
        """A no-host plan gives back only this change's lock, never an apply's or a sibling's."""
        if self.locks is None or self._has_applied(cr_id, inventory):
            return
        current = [self.latest_plan(cr_id, inventory, p.name) for p in self.cfg.projects(inventory)]
        if not any(plan and plan.get("sha") == sha and not matched_no_hosts(plan) for plan in current):
            self.locks.release(inventory, cr_id)

    # ---- commands ------------------------------------------------------------------------------

    def policy_check(self) -> list[str]:
        return policy.check(self.repo, self.cfg.policy)

    def plan(self, cr_id: int, sha: str, user: str, inventory: str | None = None,
             limit: str | None = None, tags: str | None = None,
             skip_tags: str | None = None, resolved: tuple | None = None, playbook: str | None = None,
             extra_vars: dict | None = None) -> Outcome:
        """Check-mode run of the change's scope. `limit` (#102, `/ferry plan --limit`): an Ansible
        pattern that narrows it; the hosts it leaves out are listed as excluded, not run.
        `resolved`: (patterns, hosts) from `reaches_hosts`, used when the patterns are still these.
        `playbook` (`/ferry plan -p`): one named project, or the first/default project when omitted."""
        assert self.vcs is not None
        inv = self.cfg.inventory(inventory)
        try:
            playbook = self.cfg.select_playbook(playbook)
            if self.cfg.playbooks and playbook not in [p.name for p in self.cfg.projects(inv.name)]:
                raise ValueError("that playbook does not run on this inventory")
        except ValueError as e:
            return self._refuse("plan", cr_id, inv.name, sha, [Why("bad_request", str(e))])
        from .run_tags import validate_tags
        try:
            validate_tags(tags)
            validate_tags(skip_tags)
            if extra_vars is not None and not self.cfg.playbooks:
                raise ValueError(variables.NAMED_PROJECT_REQUIRED)
            project = next(p for p in self.cfg.projects(inv.name) if p.name == playbook)
            variables.validate(extra_vars, project.extra_vars)
        except ValueError as e:
            return self._refuse("plan", cr_id, inv.name, sha, [Why("bad_request", str(e))])
        bad = limits_mod.problem(limit)
        if limit is not None and self.cfg.scope_all(playbook):
            return self._refuse("plan", cr_id, inv.name, sha, [self.scope_all_limit_reason(playbook)])
        if bad:
            return self._refuse("plan", cr_id, inv.name, sha, [Why("bad_request", bad)])
        # A closed or merged MR never sends another close event, so a lock it took would never be
        # released, and nobody can merge what the plan is for: refuse, as for apply.
        cr = self.vcs.get_change_request(cr_id)
        if not cr.open:
            return self._refuse("plan", cr_id, inv.name, sha, [Why("change_closed", f"MR is {cr.state}: ferry only plans open MRs")])
        base = self.base_reason(cr)
        if base:
            return self._refuse("plan", cr_id, inv.name, sha, [base])
        violations = self.policy_check()
        if violations:
            return self._refuse("plan", cr_id, inv.name, sha, [Why("policy", "policy check failed:")] + violations)
        with tracing.span("ferry.scope", {"ferry.inventory": inv.name}) as scope_span:
            files = self.vcs.changed_files(cr_id)
            if not self.cfg.playbooks and self.config_from_default_branch:
                for notice in self.project_notices(cr_id, inv.name, files):
                    self._post(cr_id, self.red.text(notice))
            sc = self.scope_for(files, inv.name, playbook)
            behind, behind_why = self.divergence(cr)
            warnings = [behind_why + "; ferry will refuse to apply it until then"] if behind_why else []
            if self.cfg.scope_all(playbook) and not sc.empty:
                token = ("scope:all", self._scope_files(files))
                reach = resolved[1] if resolved is not None and resolved[0] == token else self.project_reach(files, inv.name, playbook)
                sc.resolved_empty = not reach.reaches
                sc.reasons.extend(reach.reasons)
                if reach.reaches:
                    warnings.append("scope: all includes every host of this project's plays; expected differences still follow the changed files")
                    if tags is not None or skip_tags is not None:
                        warnings.append("--tags and --skip-tags can leave out whole hosts: this plan can be applied, but the project "
                                        "is complete only after a plan and apply without them")
            elif sc.everything and sc.narrow:
                # #120: the plays' host patterns, resolved by Ansible against this inventory. Before the
                # lock: an inventory they don't reach is out of scope and must not wait on anyone.
                if resolved is not None and tuple(resolved[0]) == tuple(sc.narrow):
                    hosts = resolved[1]
                else:
                    hosts = limits_mod.resolve_hosts(self.runner, inv.path, sc.narrow)
                if hosts is None:
                    warnings.append("ferry couldn't resolve the changed plays' host patterns with Ansible, "
                                    "so it planned every host")
                elif not hosts:
                    sc.resolved_empty = True
            scope_span.set_attributes({"ferry.scope.everything": bool(sc.everything), "ferry.scope.empty": bool(sc.empty),
                                       "ferry.changed_files": len(files)})
        meta = {
            "v": 1,
            "inventory": inv.name,
            "sha": sha,
            "limit": sc.limit,
            "everything": sc.everything,
            "noop": sc.empty,
            "config": variables.config_digest(self.cfg.digest(), extra_vars),
            "at": self.clock(),
        }
        if self.cfg.scope_all(playbook):
            meta.update(scope_mode="all", scope_files=self._scope_files(files))
        for key, value in (("tags", tags), ("skip_tags", skip_tags), ("playbook", playbook), ("extra_vars", extra_vars)):
            if value is not None:
                meta[key] = value
        if limit is not None:
            meta["user_limit"] = limit
        if behind != 0:  # behind the base, or unknown: never auto-passed (apply.auto_pass_unchanged)
            meta["behind"] = behind
        if sc.resolved_empty:
            meta["resolved_empty"], meta["narrow"] = True, sc.narrow
        if sc.empty:
            return self._noop_plan(cr_id, inv.name, sha, sc, meta, warnings)
        conflict = self._lock_conflict(inv.name, cr_id, sha, user)
        if conflict:
            return self._refuse("plan", cr_id, inv.name, sha, [conflict])
        run_limit, excluded = sc.limit, []
        if limit is not None:
            # After the lock: resolving runs Ansible on the change's inventory (in the runner).
            with tracing.span("ferry.limit", {"ferry.inventory": inv.name}) as limit_span:
                res = limits_mod.resolve(self.runner, inv.path, limit,
                                         None if sc.everything else sorted(sc.patterns), inv.name)
                limit_span.set_attribute("ferry.limit.refused", bool(res.refusal))
            if res.refusal:
                return self._refuse("plan", cr_id, inv.name, sha, [res.refusal])
            run_limit, excluded = res.run_limit, res.excluded
            meta["run_limit"] = run_limit
        live = self._live_begin("plan", cr_id, inv.name, sha, user, run_limit, self._expect_of(cr, sc))
        try:
            return self._plan_run(cr_id, cr, inv, sha, user, sc, meta, warnings, run_limit, excluded, limit, tags,
                                  skip_tags, live)
        finally:
            self._live_close(live)

    def _plan_run(self, cr_id, cr, inv, sha, user, sc, meta, warnings, run_limit, excluded, limit, tags, skip_tags,
                  live) -> Outcome:
        run = self._run(RunRequest(self.cfg.playbook_path(meta.get("playbook")), inv.path, run_limit, check=True, diff=True,
                                   tags=tags, skip_tags=skip_tags), live, extra_vars=meta.get("extra_vars"))
        if (limit is None and not sc.everything and sc.patterns and not run.hosts
                and NO_HOSTS_MARK in (run.log_tail or "")):
            # #151: the scope's plain patterns (groups/hosts from roles or vars) match no host in this
            # inventory, e.g. a role for one inventory's group planned against another inventory.
            # Ansible refuses to run; that is "nothing to plan here", not a failed plan.
            sc.resolved_empty = True
            meta["noop"], meta["resolved_empty"], meta["narrow"] = True, True, sorted(sc.patterns)
            self._live_close(live, "Nothing to plan", "the change's hosts are not in this inventory")
            return self._noop_plan(cr_id, inv.name, sha, sc, meta, warnings)
        meta["clean"] = run.clean
        meta["counts"] = run.counts()
        if self.plan_observer:
            self.plan_observer(inv.name, sha, cr_id, sorted(run.hosts),
                               **({"playbook": meta["playbook"]} if meta.get("playbook") else {}))
        if run.deferred:
            # #154: hosts a guard deferred. The plan stays clean; apply runs on the plan's hosts minus
            # these (a comma-separated limit, so it composes with the scope or a --limit).
            meta["deferred"] = run.deferred
            if self.cfg.scope_all(meta.get("playbook")):
                warnings.append("scope: all cannot apply while any planned host is deferred; plan again once all hosts are free")
            else:
                base = [meta["run_limit"]] if isinstance(meta.get("run_limit"), str) else (
                    sorted(sc.patterns) if sc.patterns and not sc.everything else ["all"])
                meta["apply_limit"] = ",".join(base + [f"!{h}" for h in sorted(run.deferred)])
        if self.cfg.scope_all(meta.get("playbook")):
            meta["coverage"] = run.coverage
            why = self._uncovered(meta)
            if why and tags is None and skip_tags is None:  # with them, the warning is there already
                warnings.append(f"{why}. This plan can be applied, but it doesn't complete the project")
        self._stamp(meta, run.clean)
        body = render.plan_comment(inv.name, sha, sc, run, meta, self.red, self.cfg.max_comment_chars, self.job_url,
                                   warnings=warnings, marker_key=self.marker_key, excluded=excluded,
                                   trace_id=tracing.trace_id(), **self._apply_how(),
                                   **self._report("plan", cr, inv.name, sha, sc, run, user, meta, live=live))
        self._post(cr_id, body)
        return Outcome(run.clean, "plan", run=run, note_body=body, extra=meta)

    def _noop_plan(self, cr_id: int, inventory: str, sha: str, sc, meta: dict, warnings: list[str]) -> Outcome:
        meta["clean"] = True
        self._stamp(meta, True)
        body = render.plan_comment(inventory, sha, sc, None, meta, self.red, self.cfg.max_comment_chars, self.job_url,
                                   warnings=warnings, marker_key=self.marker_key, trace_id=tracing.trace_id(),
                                   **self._apply_how())
        self._post(cr_id, body)
        if not self.cfg.playbooks:
            self.release_unused_lock(cr_id, sha, inventory)
        return Outcome(True, "plan", note_body=body, extra=meta)

    def apply_checks(self, cr_id: int, sha: str, user: str, inventory: str, playbook: str | None = None) -> tuple[list[str], dict | None]:
        assert self.vcs is not None
        reasons: list[str] = []
        if self.apply_guard:
            blocked = self.apply_guard(inventory)
            if blocked:
                return [blocked], None
        rules = self.cfg.apply_for(inventory)  # top-level apply rules plus this inventory's overrides
        cr = self.vcs.get_change_request(cr_id)
        if not cr.open:
            reasons.append(Why("change_closed", f"MR is {cr.state}"))
        if cr.head_sha != sha:
            reasons.append(Why("head_moved", f"this run is for `{sha[:8]}` but the MR head is `{cr.head_sha[:8]}`; "
                               "re-run for the newest commit"))
        base = self.base_reason(cr)  # live state: a PR retargeted after its plan is caught here
        if base:
            reasons.append(base)
        if cr.draft:
            reasons.append(Why("not_mergeable", "MR is a draft"))
        if cr.has_conflicts:
            reasons.append(Why("not_mergeable", "MR has merge conflicts"))
        if not cr.discussions_resolved:
            reasons.append(Why("not_mergeable", "MR has unresolved blocking discussions"))
        for r in cr.blocked_reasons:
            reasons.append(Why(MERGE_STATES.get(r, "not_mergeable"), f"MR is not mergeable ({r})"))
        # The code host's own rules (GitHub branch protection / rulesets) on top of ferry's: ferry never
        # applies what the host would refuse to merge. Only for the head being applied; a stale run is
        # already refused above.
        if cr.open and cr.head_sha == sha:
            reasons.extend(self.vcs.merge_rule_blockers(cr))
            _, behind_why = self.divergence(cr)  # live: the base may have moved since the plan
            if behind_why:
                reasons.append(behind_why)
        # An approval counts only from someone who could apply it themselves: on a public GitHub repo
        # anyone can leave an approving review, and the code host's own rules may not require more.
        # ferry's own account never counts (a job that got hold of its credentials could approve).
        # Nor does one from someone who wrote part of the change (#25): authored, committed or pushed
        # commits in it. allow_author_approval is the one opt-out, for solo repos.
        bot = self.vcs.bot_username()
        solo = rules.allow_author_approval
        contributors: set[str] = set()
        if not solo:
            try:
                contributors = {c.lower() for c in self.vcs.contributors(cr) | set(self.pushers(cr_id))}
            except Exception as e:
                status = getattr(e, "status", None)
                reasons.append(Why("code_host_failed", f"ferry couldn't tell who pushed to this MR ({type(e).__name__}"
                                   + (f", HTTP {status}" if status else "") + "), so no approval counts; try again"))
                contributors = None
        approvers, excluded = [], []
        # apply.keep_approval_on_same_diff: an approval of an earlier head with the same diff (a pure
        # rebase) counts too. The backend decides "same diff" and fails closed when it can't tell.
        found = (self.vcs.approvers(cr_id, same_diff=True) if rules.keep_approval_on_same_diff
                 else self.vcs.approvers(cr_id))
        for a in found:
            if a == bot or not self.vcs.can_apply(a):
                continue
            if not solo and (a == cr.author or contributors is None or a.lower() in contributors):
                if a != cr.author and contributors is not None:
                    excluded.append(a)
                continue
            approvers.append(a)
        if len(approvers) < rules.min_approvals:
            reasons.append(Why(
                "approval_missing", f"needs {rules.min_approvals} approval(s)"
                + ("" if solo else " from someone other than the author and anyone who pushed to it")
                + " with write access (Developer+ on GitLab)"
                + f", has {len(approvers)}"
            ))
            for a in excluded:
                reasons.append(Why("approval_missing", f"the approval from `{a}` doesn't count: `{a}` pushed or "
                                   "authored commits in this MR"))
        allowed = rules.allowed_users
        if allowed and user not in allowed:
            reasons.append(Why("not_allowed", f"`{user}` is not in apply.allowed_users"
                               + (f" for `{inventory}`" if self.cfg.inventory(inventory).apply.get("allowed_users") else "")))
        # Both checks: being listed doesn't outlive losing access to the repo.
        if not self.vcs.can_apply(user):
            reasons.append(Why("not_allowed", f"`{user}` may not apply here (needs Developer+ on GitLab, write on GitHub)"))

        kind, plan = self._latest_plan_or_unlock(cr_id, inventory, playbook)
        if kind == "unlock":
            who = (plan or {}).get("user")
            reasons.append(Why("plan_missing", f"the lock was released with `/ferry unlock`{f' by `{who}`' if who else ''} "
                               "after the latest plan: re-run the plan"))
            plan = None
        elif plan is None:
            reasons.append(Why("plan_missing", "no ferry plan on this MR yet"
                               + (f" for playbook `{playbook}`" if playbook else "")))
        else:
            if self.plan_guard:
                stale = self.plan_guard(cr_id, inventory, plan)
                if stale:
                    reasons.append(Why("plan_outdated", stale))
            if plan.get("sha") != cr.head_sha:
                reasons.append(Why("plan_outdated", f"latest plan is for `{str(plan.get('sha'))[:8]}`, not the MR head "
                                   f"`{cr.head_sha[:8]}`: re-run the plan"))
            if plan.get("config") != variables.config_digest(self.cfg.digest(), plan.get("extra_vars")):
                reasons.append(Why("plan_outdated", "effective config changed since the plan (ferry.yaml or upgrade "
                                   "defaults): re-run the plan"))
            deferred = plan.get("deferred") if isinstance(plan.get("deferred"), dict) else {}
            if self.cfg.scope_all(playbook):
                if plan.get("deferred"):
                    reasons.append(Why("hosts_deferred", "scope: all requires every host: plan again with no deferred hosts before applying"))
                if self._narrow_all_plan(plan):
                    reasons.append(Why("plan_outdated", "scope: all requires an unrestricted all-host plan: re-run the plan"))
            if deferred and len(deferred) >= int((plan.get("counts") or {}).get("hosts", 0) or 0):
                # #154: nothing left to apply; ansible would refuse an empty limit anyway.
                reasons.append(Why("hosts_deferred", "every planned host is deferred "
                                   f"({', '.join(f'`{h}`' for h in sorted(deferred))}): plan again once they're free"))
            if rules.require_clean_plan and not plan.get("clean"):
                reasons.append(Why("plan_not_clean", "latest plan was not clean (failed, unreachable or blocked hosts); "
                                   "if a host is down on purpose, plan without it: `/ferry plan --limit 'all:!HOST'`"))
            if "user_limit" in plan and not plan.get("noop") and not isinstance(plan.get("run_limit"), str):
                reasons.append(Why("plan_outdated", "latest plan's limit can't be read: re-run the plan"))
            from .run_tags import validate_tags
            try:
                validate_tags(plan.get("tags"))
                validate_tags(plan.get("skip_tags"))
            except ValueError:
                reasons.append(Why("plan_outdated", "latest plan's tags can't be read: re-run the plan"))
            if "extra_vars" in plan:
                try:
                    project = next(p for p in self.cfg.projects(inventory) if p.name == playbook)
                    if plan["extra_vars"] is None:
                        raise ValueError("unreadable extra variables")
                    variables.validate(plan["extra_vars"], project.extra_vars)
                except (ValueError, StopIteration):
                    reasons.append(Why("plan_outdated", "latest plan's extra variables can't be read or are not allowed: re-run the plan"))
            if "playbook" in plan and plan["playbook"] not in [p.name for p in self.cfg.projects()]:
                reasons.append(Why("plan_outdated", "latest plan's playbook isn't in ferry.yaml's `playbooks`: re-run the plan"))
            age_h = (self.clock() - float(plan.get("at", 0))) / 3600
            if age_h > rules.max_plan_age_hours:
                reasons.append(Why("plan_outdated", f"latest plan is {age_h:.1f}h old (max {rules.max_plan_age_hours}h): "
                                   "re-run the plan"))
        return reasons, plan

    def _apply_blockers(self, cr_id: int, sha: str, user: str, inventory: str, playbook: str | None = None) -> tuple[list[str], dict | None]:
        """Every reason not to apply (apply_checks, the policy, the plan's scope); no runner needed."""
        assert self.vcs is not None
        violations = self.policy_check()
        reasons, plan = self.apply_checks(cr_id, sha, user, inventory, playbook)
        if violations:
            reasons += [Why("policy", "policy check failed:")] + violations
        if plan is not None and not reasons:
            # Recompute scope at this SHA: it must be exactly what was planned.
            sc = self.scope_for(self.vcs.changed_files(cr_id), inventory, plan.get("playbook"))
            if (self.cfg.scope_all(playbook) and plan.get("scope_files") !=
                    self._scope_files(self.vcs.changed_files(cr_id))):
                reasons.append(Why("plan_outdated", "changed-file scope differs from the plan's: re-run the plan"))
            # #120: a plan whose play patterns matched no host here is a noop for this same scope only
            bound = sc.narrow if sc.everything else (sorted(sc.patterns) or None)
            noop = sc.empty or (bool(plan.get("resolved_empty")) and bound is not None
                                and bound == plan.get("narrow"))
            if sc.limit != plan.get("limit") or noop != bool(plan.get("noop")):
                reasons.append(Why("plan_outdated", "scope differs from the plan's: re-run the plan"))
        return reasons, plan

    def bare_apply_reason(self, inventory: str | None) -> str | None:
        """apply.require_inventory: with several inventories, each must be named (#27)."""
        if inventory is None and self.cfg.apply.require_inventory and len(self.cfg.inventories) > 1:
            names = ", ".join(f"`{i.name}`" for i in self.cfg.inventories)
            return Why("bad_request", f"name the inventory to apply (apply.require_inventory): one of {names}")
        return None

    def apply_precheck(self, cr_id: int, sha: str, user: str, inventory: str | None = None, playbook: str | None = None) -> Outcome | None:
        """The apply gates alone, before anything is spent on the run (credentials, a certificate):
        the refusal (posted, as apply would) if any gate fails, else None. apply() checks again."""
        inv = self.cfg.inventory(inventory)
        try:
            playbook = self.cfg.select_playbook(playbook)
            if self.cfg.playbooks and playbook not in [p.name for p in self.cfg.projects(inv.name)]:
                raise ValueError("that playbook does not run on this inventory")
        except ValueError as exc:
            return self._refuse("apply", cr_id, inv.name, sha, [Why("bad_request", str(exc))])
        bare = self.bare_apply_reason(inventory)
        if bare:
            return self._refuse("apply", cr_id, inv.name, sha, [bare])
        reasons, plan = self._apply_blockers(cr_id, sha, user, inv.name, playbook)
        held = self.locks.get(inv.name) if self.locks is not None else None
        if not reasons and held is not None and held.holder != cr_id and not (plan or {}).get("noop"):
            # Reuse the fail-closed holder classification; it checks live state and only takes
            # over a definitely stale lock. A live conflict refuses the whole batch preflight.
            conflict = self._lock_conflict(inv.name, cr_id, sha, user)
            if conflict:
                reasons.append(conflict)
        return self._refuse("apply", cr_id, inv.name, sha, reasons) if reasons else None

    def apply(self, cr_id: int, sha: str, user: str, inventory: str | None = None,
              expected_plan: dict | None = None, playbook: str | None = None, ran=None) -> Outcome:
        """`ran(outcome)`: called once Ansible has run, before the result is posted (#194), so what the
        driver keeps of an apply is saved by the time its comment says that it is done. It returns None, or
        the hosts it couldn't save: then the result says so, and the outcome isn't ok."""
        assert self.vcs is not None
        inv = self.cfg.inventory(inventory)
        try:
            playbook = self.cfg.select_playbook(playbook)
            if self.cfg.playbooks and playbook not in [p.name for p in self.cfg.projects(inv.name)]:
                raise ValueError("that playbook does not run on this inventory")
        except ValueError as exc:
            return self._refuse("apply", cr_id, inv.name, sha, [Why("bad_request", str(exc))])
        bare = self.bare_apply_reason(inventory)
        if bare:
            return self._refuse("apply", cr_id, inv.name, sha, [bare])
        reasons, plan = self._apply_blockers(cr_id, sha, user, inv.name, playbook)
        if expected_plan is not None and (plan != expected_plan or
                variables.identity(plan.get("extra_vars")) != variables.identity(expected_plan.get("extra_vars"))):
            reasons.append(Why("plan_outdated", "latest plan changed since the apply precheck: re-run apply after reviewing "
                               "the new plan"))
        if reasons:
            return self._refuse("apply", cr_id, inv.name, sha, reasons)
        assert plan is not None
        if plan.get("noop"):
            why = "no host is affected"
            if self.cfg.scope_all(playbook) and plan.get("resolved_empty"):  # true when it was planned, not looked up again
                why = "the plan found that the change reaches no host of this project"
            body = f"### ferry apply: `{inv.name}` @ `{sha[:8]}`\n\nNothing to apply: {why}."
            body += render.variable_selection(plan, self.red)
            body += render.task_selection(plan, self.red)
            self._post(cr_id, body)
            return Outcome(True, "apply", note_body=body, extra=plan)
        conflict = self._lock_conflict(inv.name, cr_id, sha, user)
        if conflict:
            return self._refuse("apply", cr_id, inv.name, sha, [conflict])
        # Exactly the plan's limit: the scope's, or the run limit a `/ferry plan --limit` recorded (#102).
        run_limit = plan.get("run_limit") if "user_limit" in plan else plan.get("limit")
        if isinstance(plan.get("apply_limit"), str):
            run_limit = plan["apply_limit"]  # #154: the plan minus the hosts a guard deferred
        try:
            cr0 = self.vcs.get_change_request(cr_id)
            expect = self._expect_of(cr0, self.scope_for(self.vcs.changed_files(cr_id), inv.name, plan.get("playbook")))
        except Exception:  # noqa: BLE001 - only the live page's "unexpected" needs it
            expect = None
        live = self._live_begin("apply", cr_id, inv.name, sha, user, run_limit, expect,
                                plan_run=(plan.get("audit") or {}).get("id"))
        try:
            return self._apply_run(cr_id, inv, sha, user, plan, run_limit, live, ran)
        finally:
            self._live_close(live)

    def _apply_run(self, cr_id, inv, sha, user, plan, run_limit, live, ran=None) -> Outcome:
        if self.cfg.playbooks:
            # Persist uncertainty before the runner can mutate anything. An interrupted retry
            # must invalidate an older success, even when no final result can be posted.
            attempt = {"inventory": inv.name, "playbook": plan.get("playbook"), "sha": sha,
                       "plan_digest": self._plan_digest(plan), "at": self.clock()}
            if "extra_vars" in plan:
                attempt["extra_vars"] = plan["extra_vars"]
            text = (f"### ferry apply: {render.inline(inv.name)} / "
                    f"{render.inline(str(plan.get('playbook')))} started\n\n"
                    "The inventory gate stays closed until this attempt finishes cleanly.")
            self._post(cr_id, self.red.text(text) + "\n\n" + render.marker("apply_start", attempt, self.marker_key))
        # Only now the running record: a comment that couldn't be posted must not leave a block behind.
        named = {"playbook": plan["playbook"]} if plan.get("playbook") else {}
        if "extra_vars" in plan:
            named["extra_vars"] = plan["extra_vars"]
        context = (self.apply_context(inv.name, sha, cr_id, [], audit_id=self._execution_audit_id(live), **named)
                   if self.apply_context else nullcontext({}))
        with context as execution:
            return self._apply_run_result(cr_id, inv, sha, user, plan, run_limit, live, ran, execution)

    def _apply_run_result(self, cr_id, inv, sha, user, plan, run_limit, live, ran, execution):
        run = self._run(RunRequest(self.cfg.playbook_path(plan.get("playbook")), inv.path, run_limit, check=False, diff=True,
                                   tags=plan.get("tags"), skip_tags=plan.get("skip_tags")), live, execution,
                        extra_vars=plan.get("extra_vars"))
        execution.get("record_result", lambda result: None)(run)
        execution["result"] = run
        meta = {"v": 1, "inventory": inv.name, "sha": sha, "limit": plan.get("limit"), "ok": run.clean,
                "at": self.clock(), "user": user, "counts": run.counts(), "killed_at_limit": run.timed_out,
                "ended": run.ended_by_itself,
                "plan_at": plan.get("at"), "plan_digest": self._plan_digest(plan), "config": plan.get("config")}
        if execution.get("run_id"):
            meta["run_id"] = execution["run_id"]
            if self.audit is not None:
                # Audit is built before _stamp; do not change legacy marker semantics.
                meta["_execution_job"] = execution.get("job")
        if execution.get("audit_id"):
            meta["_audit_id"] = execution["audit_id"]
        for key in ("tags", "skip_tags", "playbook", "extra_vars"):
            if key in plan:
                meta[key] = plan[key]
        if self.cfg.scope_all(plan.get("playbook")):
            meta["coverage"] = run.coverage
        if "user_limit" in plan:
            meta["user_limit"], meta["run_limit"] = plan.get("user_limit"), run_limit
        if isinstance(plan.get("deferred"), dict) and plan["deferred"]:
            meta["skipped_deferred"] = sorted(plan["deferred"])
        if run.deferred:
            meta["deferred"] = run.deferred
        try:
            cr = self.vcs.get_change_request(cr_id)
            sc = self.scope_for(self.vcs.changed_files(cr_id), inv.name, plan.get("playbook"))
        except Exception:  # noqa: BLE001 - only the report's "expected" needs these; apply already ran
            cr, sc = None, None
        extra = (self._report("apply", cr, inv.name, sha, sc, run, user, meta, cr_id, live=live)
                 if cr is not None or self.audit is not None else {})
        rep = extra.get("rep")
        inventory_block = self.apply_guard(inv.name) if not run.ended_by_itself and self.apply_guard else None
        out = Outcome(run.clean, "apply", run=run, extra=meta,
                      expect=report_mod.expect_dict(rep.expect) if rep is not None else None)
        unsaved = ran(out) if ran is not None else None
        if unsaved is not None:
            meta["unsaved"], out.ok = unsaved, False
        self._stamp(meta, out.ok)
        out.note_body = render.apply_comment(
            inv.name, sha, run, meta, self.red, self.cfg.max_comment_chars, self.job_url,
            marker_key=self.marker_key, trace_id=tracing.trace_id(), scope=sc,
            inventory_block=inventory_block, **extra)
        self._post(cr_id, out.note_body)
        return out

    def _execution_audit_id(self, live):
        if self.audit is None:
            return None
        from .audit import new_run_id
        return live.id if live is not None else new_run_id(self.clock())

    def catchup(self, sha: str, inventory: str, hosts: list[str], *, check: bool, change: int | None = None,
                catchup_of: str | None = None, user: str = "ferry catch-up",
                expect: dict | None = None) -> tuple[RunResult, str | None]:
        """#154: run the default branch at `sha` on just `hosts` (hosts an earlier apply skipped because a
        guard deferred them): check mode first, then for real on the hosts that planned clean. Posts no
        comment; with an audit sink the run is recorded (linked to `catchup_of`). Returns (run, audit id)."""
        inv = self.cfg.inventory(inventory)
        limit = ",".join(sorted(hosts))
        exp = {k: set(v) for k, v in (expect or {}).items() if k in ("roles", "hosts", "groups", "classes")}
        action = "catch-up plan" if check else "catch-up apply"
        live = self._live_begin(action, change, inventory, sha, user, "catch-up",
                                {k: sorted(v) for k, v in exp.items()} or {"hosts": sorted(hosts)}, catchup_of=catchup_of)
        try:
            return self._catchup_run(inv, inventory, sha, hosts, limit, check, change, catchup_of, user, exp, live)
        finally:
            self._live_close(live)

    def _catchup_run(self, inv, inventory, sha, hosts, limit, check, change, catchup_of, user, exp, live):
        context = (self.apply_context(inventory, sha, change, hosts, audit_id=self._execution_audit_id(live))
                   if not check and self.apply_context else nullcontext({}))
        with context as execution:
            return self._catchup_result(inv, inventory, sha, hosts, limit, check, change, catchup_of,
                                        user, exp, live, execution)

    def _catchup_result(self, inv, inventory, sha, hosts, limit, check, change, catchup_of, user, exp, live, execution):
        run = self._run(RunRequest(self.cfg.playbook, inv.path, limit, check=check, diff=True), live, execution)
        execution.get("record_result", lambda result: None)(run)
        execution["result"] = run
        rid = None
        if self.audit is not None:
            # #158: a catch-up applies the original run's approved change set, so what that run expected
            # is expected here. Rows recorded before 0.17 carry no expectation: their hosts are the ones
            # the change targeted, so they are what's expected.
            rep = report_mod.build(run, None, self.cfg.report.classes, self.red, exp or {"hosts": set(hosts)})
            rep.expect.source = f"catch-up of {catchup_of}" if catchup_of else "catch-up"
            meta = {"run_limit": limit, "catchup_of": catchup_of, "at": self.clock(),
                    "run_id": execution.get("run_id"), "job": execution.get("job"),
                    "_audit_id": execution.get("audit_id")}
            self._audit("catch-up plan" if check else "catch-up apply", None, change, inventory, sha, None, run,
                        rep, user, meta, live)
            rid = (meta.get("audit") or {}).get("id")
        return run, rid

    def unlock_for_commit(self, sha: str, inventory: str | None = None) -> list[int]:
        """After a merge to main: release locks held by the MRs that contained this commit."""
        assert self.vcs is not None and self.locks is not None
        released = []
        invs = [self.cfg.inventory(inventory)] if inventory else self.cfg.inventories
        for cr_id in self.vcs.change_requests_for_commit(sha):
            for inv in invs:
                if self.locks.release(inv.name, cr_id):
                    released.append(cr_id)
        return released

    # ---- drift ---------------------------------------------------------------------------------

    def drift(self, sha: str, inventory: str | None = None, write_report: bool = True,
              out_dir: str | Path | None = None, observer=None) -> Outcome:
        """Check-mode run over every host at `sha` (main). Writes per-host metrics to each host's
        textfile collector (via ferry's drift_report playbook) and a combined .prom/.json locally."""
        inv = self.cfg.inventory(inventory)
        if self.cfg.playbooks:
            return self._drift_projects(sha, inv, write_report, out_dir, observer)
        check = RunRequest(self.cfg.playbook, inv.path, None, check=True, diff=True)
        if self.start_guard is not None:
            self.start_guard(check, None)
        run = tracing.run(self.runner, check, redact=self.red.text)
        now = self.clock()
        metrics = {}
        report_hosts = []
        summary = {}
        for name, h in sorted(run.hosts.items()):
            summary[name] = {"state": h.state, "changed": h.changed, "failed": h.failed, "blocked": h.blocked}
            if h.unreachable or h.blocked:
                continue  # can't (or mustn't) write there; its textfile goes stale -> alert
            metrics[name] = drift_textfile(inv.name, sha, now, h.changed, h.failed)
            report_hosts.append(name)
        out = Path(out_dir) if out_dir else None
        if out is not None:
            out.mkdir(parents=True, exist_ok=True)
            (out / "drift.json").write_text(json.dumps({"sha": sha, "inventory": inv.name, "at": now,
                                                        "hosts": summary}, indent=2, sort_keys=True))
            (out / "drift.prom").write_text(drift_combined(inv.name, sha, now, run))
        report_rc = None
        if write_report and report_hosts and self.start_guard is not None:
            try:  # the check run can take long, and the report writes on the hosts: only while ferry owns the state
                self.start_guard(check, None)
            except RunNotStarted as e:
                log.warning("drift report for %s not written on the hosts: %s", inv.name, e)
                write_report = False
        if write_report and report_hosts:
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                json.dump({
                    "ferry_report_hosts": ",".join(report_hosts),
                    "ferry_drift_metrics": metrics,
                    "ferry_textfile_dir": self.cfg.drift.textfile_dir,
                    "ferry_textfile_name": self.cfg.drift.textfile_name,
                    "ferry_report_pre_role": self.cfg.drift.report_pre_role,
                    "ferry_report_become": self.cfg.drift.become,
                }, fh)
                vars_file = fh.name
            try:
                rep = self.runner.run(RunRequest(str(PLAYBOOK_DIR / "drift_report.yml"), inv.path,
                                                 ",".join(report_hosts), check=False, diff=False,
                                                 extra_vars_file=vars_file,
                                                 extra_env={"ANSIBLE_ROLES_PATH": str(self.repo / self.cfg.scope.roles_dir)}))
                report_rc = rep.rc
            finally:
                Path(vars_file).unlink(missing_ok=True)
        drifted = [n for n, s in summary.items() if s["changed"]]
        ok = run.rc in (0, 2) and not any(s["state"] in ("failed", "unreachable") for s in summary.values())
        return Outcome(ok, "drift", run=run, extra={"drifted": drifted, "hosts": summary, "report_rc": report_rc})

    def _drift_run(self, request):
        # Guards are outside the error isolation: losing state stops the whole inventory batch.
        if self.start_guard is not None:
            self.start_guard(request, None)
        refusal = None
        try:
            run = tracing.run(self.runner, request, redact=self.red.text)
        except Exception as exc:
            from .s3state import Away, Fenced
            if isinstance(exc, (Away, Fenced)):
                raise
            if isinstance(exc, RunNotStarted):
                refusal = Why(why_mod.cause_of(exc), "Ansible was not started")
            run = RunResult(rc=1, ended=False, log=type(exc).__name__)
        if self.finish_guard is not None:
            self.finish_guard(request, run, None)
        return run, refusal

    def _drift_projects(self, sha, inv, write_report, out_dir, observer):
        """One check per configured project, then one host-local merge/write, never sibling overwrites."""
        projects = [p for p in self.cfg.projects(inv.name) if p.drift]
        results, targets, metrics, patterns = {}, {}, {}, {}
        blocked, report_hosts, unreachable, reachable = set(), set(), set(), set()
        combined, failed = [], {}
        for project in projects:
            if observer:
                observer(project.name, None)
            # Target discovery runs in the same isolated runner as the check, not in the service.
            listed, discovery_refusal = self._drift_run(RunRequest(
                project.path, inv.path, check=True, diff=False, list_hosts=True,
                extra_env={"ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED": "True"}))
            hosts = drift_listed_hosts(listed)
            targets[project.name] = hosts
            check = RunRequest(project.path, inv.path)
            run, check_refusal = self._drift_run(check)
            report_hosts.update(hosts if hosts is not None else run.hosts)
            # Empty/meta-only targets in a normally ended rc-0 run are zero-change checks.
            if hosts is not None and run.ended_by_itself and run.rc == 0:
                for name in hosts:
                    run.hosts.setdefault(name, HostResult(name))
            now = self.clock()
            summary = {}
            if run is not None:
                for name, host in sorted(run.hosts.items()):
                    summary[name] = {"state": host.state, "changed": host.changed, "failed": host.failed}
                    (unreachable if host.unreachable else reachable).add(name)
                    if host.blocked or host.deferred:
                        blocked.add(name)
                    if (hosts is not None and name in hosts and run.ended_by_itself
                            and not host.unreachable and not host.blocked and not host.deferred):
                        metrics.setdefault(name, {})[project.name] = drift_samples(drift_textfile(
                            inv.name, sha, 0 if host.failed else now, host.changed, host.failed, project.name))
                        if host.failed:
                            failed.setdefault(name, []).append(project.name)
                combined.append(drift_combined(inv.name, sha, now, run, project.name))
            missing = sorted(set(hosts or []) - run.hosts.keys())
            not_checked = sorted(set(missing) | {name for name, h in run.hosts.items()
                                 if h.blocked or h.deferred or h.unreachable or not run.ended_by_itself})
            ok = (hosts is not None and run.ended_by_itself and run.rc in (0, 2) and not missing
                  and not any(h.state in ("failed", "unreachable") for h in run.hosts.values()))
            extra = {"playbook": project.name, "ok": ok, "hosts": summary, "not_reached": missing,
                     "not_checked": not_checked,
                     "coverage": "unknown" if hosts is None else "known"}
            out = Outcome(ok, "drift", run=run, extra=extra,
                          reasons=[r for r in (discovery_refusal, check_refusal) if r])
            if self.audit is not None and run is not None:
                self._report("drift", None, inv.name, sha, None, run, "schedule", extra)
            extra["cause"] = why_mod.of_outcome(out)
            results[project.name] = dict(extra)
            log.info("drift %s/%s: %s", inv.name, project.name, "ok" if ok else "failed")
            if observer:
                observer(project.name, out)
            # Each old sample must occur exactly once; report formatting groups projects by metric.
            label = re.escape(f'inventory="{inv.name}",playbook="{project.name}"')
            patterns[project.name] = []
            for metric, _ in DRIFT_METRICS:
                labels = label + (r',commit="[A-Za-z0-9_.-]{1,12}"' if metric == "ansible_drift_info" else "")
                value = "1" if metric == "ansible_drift_info" else "[0-9]+"
                patterns[project.name].append(rf'(?m)^{metric}\{{{labels}\}} {value}$')
        report_hosts = sorted(report_hosts - blocked - (unreachable - reachable))
        report_rc, report_cause = None, None
        if write_report and report_hosts:
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                json.dump({"ferry_report_hosts": ",".join(report_hosts), "ferry_drift_metrics": metrics,
                           "ferry_drift_allowed_hosts": report_hosts, "ferry_drift_failed": failed,
                           "ferry_drift_targets": targets, "ferry_drift_patterns": patterns,
                           "ferry_drift_headers": [drift_header(*metric) for metric in DRIFT_METRICS],
                           "ferry_drift_blocked": sorted(blocked),
                           "ferry_drift_empty": {p.name: drift_samples(drift_textfile(inv.name, sha, 0, 0, 0, p.name))
                                                 for p in projects},
                           "ferry_textfile_dir": self.cfg.drift.textfile_dir,
                           "ferry_textfile_name": self.cfg.drift.textfile_name,
                           "ferry_report_pre_role": self.cfg.drift.report_pre_role,
                           "ferry_report_become": self.cfg.drift.become}, fh)
                vars_file = fh.name
            try:
                report = RunRequest(str(PLAYBOOK_DIR / "drift_report.yml"), inv.path, ",".join(report_hosts), check=False,
                                    diff=False, extra_vars_file=vars_file,
                                    extra_env={"ANSIBLE_ROLES_PATH": str(self.repo / self.cfg.scope.roles_dir)})
                if self.start_guard is not None:
                    # Metrics reporting rechecks drift readiness, not an apply execution receipt.
                    self.start_guard(check, None)
                reported = self.runner.run(report)
                report_rc = reported.rc if reported.ended_by_itself else -1
                report_cause = why_mod.of_run(reported) if report_rc else None
            finally:
                Path(vars_file).unlink(missing_ok=True)
        cause = next((r["cause"] for r in results.values() if not r["ok"]), report_cause)
        extra = {"playbooks": results, "report_rc": report_rc, "cause": cause}
        if out_dir is not None:
            out = Path(out_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "drift.json").write_text(json.dumps({"sha": sha, "inventory": inv.name, **extra}, indent=2,
                                                       sort_keys=True))
            (out / "drift.prom").write_text(drift_grouped("".join(combined), (
                ("ansible_drift_host_state", "The host state reported by the drift check."),
                DRIFT_METRICS[1],
                ("ansible_drift_run_timestamp_seconds", "When the project drift run finished."))))
        return Outcome(all(r["ok"] for r in results.values()) and report_rc in (None, 0), "drift", extra=extra)


def matched_no_hosts(plan: dict) -> bool:
    """A clean plan whose run matched no host at all (an empty inventory, or none in the scope),
    or one with no host in scope (noop): applying this project's plan would run against nothing (#117)."""
    if not plan.get("clean"):
        return False
    if plan.get("noop"):
        return True
    counts = plan.get("counts")
    hosts = counts.get("hosts") if isinstance(counts, dict) else None
    return type(hosts) is int and hosts == 0


def unchanged(plan: dict) -> bool:
    """apply.auto_pass_unchanged: a clean check-mode run of the whole change (no --limit, --tags or
    --skip-tags) that reached at least one host, changed nothing, failed nothing and was deferred by none, of
    a head that wasn't behind its base (or unknown). Applying it would change nothing on any host."""
    if not plan.get("clean") or plan.get("noop"):
        return False
    # What a deferred host would change isn't known, and only an apply notes it for catch-up (#154).
    if plan.get("deferred") or any(k in plan for k in ("user_limit", "run_limit", "tags", "skip_tags", "behind", "extra_vars")):
        return False
    counts = plan.get("counts")
    if not isinstance(counts, dict):
        return False
    hosts, changed, failed = (counts.get(k) for k in ("hosts", "changed_tasks", "failed_tasks"))
    return (all(type(n) is int for n in (hosts, changed, failed))
            and hosts > 0 and changed == 0 and failed == 0)


def nothing_to_apply(plan: dict | None, sha: str, config_digest: str, auto_pass_unchanged: bool = False) -> bool:
    """True if the latest plan is of this head and this ferry.yaml and matched no hosts (#117), or, with
    apply.auto_pass_unchanged, changed nothing (`unchanged`): a bare apply skips that inventory instead
    of checking (and refusing) it. Anything older is checked."""
    return (isinstance(plan, dict) and "extra_vars" not in plan and plan.get("sha") == sha and plan.get("config") == config_digest
            and (matched_no_hosts(plan) or (auto_pass_unchanged and unchanged(plan))))


DRIFT_METRICS = (
    ("ansible_drift_last_run_timestamp_seconds", "When ferry last finished a check-mode drift run on this host."),
    ("ansible_drift_changed_tasks", "Tasks that check mode says would change (0 = host matches main)."),
    ("ansible_drift_failed_tasks", "Tasks that failed during the drift check (the check itself is broken)."),
    ("ansible_drift_info", "Commit the drift run compared against."),
)


def drift_header(metric, help_text):
    return f"# HELP {metric} {help_text}\n# TYPE {metric} gauge\n"


def drift_samples(text):
    return [line for line in text.splitlines() if line and not line.startswith("#")]


def drift_grouped(text, metrics):
    """One HELP/TYPE pair per metric, then all its project samples."""
    samples = drift_samples(text)
    return "".join(drift_header(metric, help_text) + "".join(
        line + "\n" for line in samples if line.startswith(metric + "{")) for metric, help_text in metrics)


def drift_textfile(inventory: str, sha: str, now: float, changed: int, failed: int,
                   playbook: str | None = None) -> str:
    lab = f'inventory="{inventory}"'
    if playbook is not None:
        lab += f',playbook="{playbook}"'
    text = ""
    for (metric, help_text), value in zip(DRIFT_METRICS, (f"{now:.0f}", changed, failed, 1)):
        labels = lab + (f',commit="{sha[:12]}"' if metric == "ansible_drift_info" else "")
        text += drift_header(metric, help_text) + f"{metric}{{{labels}}} {value}\n"
    return text


def drift_combined(inventory: str, sha: str, now: float, run: RunResult, playbook: str | None = None) -> str:
    """All hosts in one file (CI artifact / Pushgateway-style consumers); labelled by host."""
    lines = [
        "# TYPE ansible_drift_host_state gauge",
    ]
    for name, h in sorted(run.hosts.items()):
        lines.append(f'ansible_drift_host_state{{inventory="{inventory}",host="{name}",state="{h.state}"}} 1')
        lines.append(f'ansible_drift_changed_tasks{{inventory="{inventory}",host="{name}"}} {h.changed}')
    lines.append(f'ansible_drift_run_timestamp_seconds{{inventory="{inventory}",commit="{sha[:12]}"}} {now:.0f}')
    text = "\n".join(lines) + "\n"
    return text if playbook is None else text.replace("# TYPE ansible_drift_host_state gauge\n", "").replace(
        f'inventory="{inventory}"', f'inventory="{inventory}",playbook="{playbook}"')


def drift_listed_hosts(run: RunResult) -> list[str] | None:
    """Ansible --list-hosts output; a missing or incomplete section never proves no targets."""
    if run.rc or not run.ended_by_itself:
        return None
    hosts, remaining, sections = set(), 0, 0
    for line in (run.log or run.log_tail).splitlines():
        header = re.fullmatch(r"\s*hosts \((\d+)\):\s*", line)
        if header:
            if remaining:
                return None
            remaining, sections = int(header[1]), sections + 1
        elif remaining:
            host = line.strip()
            if not re.fullmatch(r"[A-Za-z0-9_.:-]+", host):
                return None
            hosts.add(host)
            remaining -= 1
    return sorted(hosts) if sections and not remaining else None
