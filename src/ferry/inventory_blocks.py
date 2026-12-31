"""Inventory quarantine after an apply whose remote effects may still be running."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import logging
import json
import re
import secrets
import threading
import uuid

from . import render
from .runner import RunNotStarted
from .why import Why

log = logging.getLogger(__name__)

LEFT_RUNNING = {"drift": "drift run", "catchup": "catch-up", "plan": "plan"}  # what a person reads


def finished_block_reason(*, ended, timed_out=False):
    """Decide quarantine from Ansible's ending, not whether its tasks succeeded.

    This does not cover remote tasks surviving lost connections, task timeouts or unawaited async.
    """
    if ended:
        return None
    return "killed at the job limit" if timed_out else "no proof that Ansible ended by itself"


class InventoryBlocks:
    def __init__(self, service):
        self.svc = service
        self.active = set()
        self.mutex = threading.RLock()

    def put(self, row, reason):
        with self.mutex:
            self._put(row, reason)

    def _new_code(self, row):
        used = {r.get("code") for r in [*self.svc.state.blocks(), *self.svc.state.block_audit(), row]}
        for _ in range(32):
            code = secrets.token_hex(4)
            if code not in used:
                return code
        raise RuntimeError("could not allocate a new block code")

    def _put(self, row, reason):
        row = {**row, "code": self._new_code(row), "reason": reason, "at": self.svc.clock()}
        if row.get("pr"):
            # Recovery order need not be chronological. Keep every cut-off's evidence so an
            # older run cannot overwrite a newer run's invalidation of the same change's plan.
            self.svc.state.safety_put("invalidated", f"{row['inventory']}:{row['pr']}:{row['run_id']}",
                                      {k: row.get(k) for k in ("inventory", "pr", "job", "started")})
        self.svc.state.block_put(row)
        log.warning("inventory blocked: inventory=%s run=%s job=%s reason=%s hosts=%s",
                    row["inventory"], row["run_id"], row.get("job"), reason, row.get("hosts"))

    def planned(self, inventory, sha, change, hosts, playbook=None):
        # Host evidence belongs in private state, not an unbounded signed comment marker.
        # A named project has its own row: another project's plan reaches other hosts.
        self.svc.state.safety_put("plan_hosts", f"{inventory}:{change}" + (f":{playbook}" if playbook else ""),
                                  dict(inventory=inventory, sha=sha, pr=change, hosts=hosts,
                                       **({"playbook": playbook} if playbook else {})))

    def select_release(self, inventory, code):
        """Select exactly one current block; possession of a code is not authorization."""
        rows = [row for row in self.svc.state.blocks() if row["inventory"] == inventory]
        if not rows:
            return [], "the inventory is not blocked"
        valid = isinstance(code, str) and re.fullmatch("[0-9a-fA-F]{8}", code)
        code = code.lower() if valid else None
        matching = [row for row in rows if row.get("code") == code] if code else []
        if len(matching) == 1:
            return matching, None
        old = code and any(row.get("code") == code and row["inventory"] == inventory
                           for row in self.svc.state.block_audit())
        if old:
            why = f"block {code} is gone and another block now stands"
        elif code:
            why = (f"the first eight-hex word {code} is interpreted as the block code, not part of the reason; "
                   "it does not name a current block")
        else:
            why = "a current eight-hex block code is required before the reason"
        current = self.refusal(inventory)
        return [], why + (". " + current if current else ". The block is no longer current")

    def _take_over(self):
        """S3, before any work of this copy: what a former owner had started may still run on its node.

        An apply has a row of its own (recover()). A drift run, a catch-up's check and a plan have none, and time
        proves nothing: a direct runner's limit is a timer in the ferry that is gone. A lock doesn't keep applies
        away either: a scheduled one would stay for good, and a change's own lock goes with the change. So each
        becomes a block: a person looks, then releases it. All in one save.
        """
        with self.mutex, self.svc.state.persistence.mutation():
            blocked = {row["run_id"] for row in self.svc.state.blocks()}
            running = [row for row in self.svc.state.safety_rows("running") if row["run_id"] not in blocked]
            for holder in ("drift", "catchup"):
                for inventory in self.svc.locks.held(holder):
                    lock = self.svc.locks.get(inventory)
                    # Only a catch-up applies under such a lock, and then nothing else runs under it: recover()
                    # makes that row the one block, or finds its result. Any other row is of an earlier run. It
                    # stays until its block is released, and that says nothing about this one.
                    applying = holder == "catchup" and any(
                        row["inventory"] == inventory and row.get("job") is None and row.get("sha") == lock.sha
                        and (row.get("started") or 0) >= lock.since for row in running)
                    if not applying:
                        self._left_running(f"{holder}-{uuid.uuid4().hex}", holder, inventory, lock.sha, lock.since)
                    self.svc.locks.release(inventory, holder)
            # Its id is the job's, so that a takeover before the job is closed, or after the release, adds nothing.
            known = blocked | {row["run_id"] for row in self.svc.state.block_audit()}
            for job in self.svc.state.unfinished_jobs():
                if job["action"] != "plan" or job["result"] != "running" or not job.get("pr"):
                    continue
                for inventory in self.svc.locks.held(job["pr"]):  # Ansible starts only after the lock is taken
                    run_id = f"plan-{job['id']}-{inventory}"
                    if job.get("inventory") in (None, inventory) and run_id not in known:
                        self._left_running(run_id, "plan", inventory, job["sha"], job["started"], job=job["id"])

    def _left_running(self, run_id, kind, inventory, sha, started, job=None):
        self._put(dict(run_id=run_id, inventory=inventory, sha=sha, pr=None, job=job, hosts=[], started=started,
                       deadline=None, left_running=kind), "ferry ended while it ran")

    @staticmethod
    def job_deadline(row):
        """Only service dispatches have an enforced job limit.

        Operator blocks have no change-request identity, including legacy rows with a
        missing/null pr. Their old service-derived deadline never bounded the remote CLI.
        """
        return row.get("deadline") if row.get("pr") is not None else None

    @staticmethod
    def unwatched(row):
        """Nothing is known to have ended this run at its job limit: without an executor the limit is a timer
        inside the ferry that started it, and that one ended first."""
        return (row.get("reason") == "ferry ended while it ran" and row.get("deadline") is not None
                and row.get("pr") is not None and not row.get("executor"))

    def release_refusal(self, rows, *, unverified=False):
        """Caller holds mutex and has authorized a person/account for this inventory."""
        if not rows:
            return "inventory is not blocked"
        if any(self.job_deadline(r) is not None and self.svc.clock() < self.job_deadline(r) for r in rows):
            return "the cut-off run's job limit has not passed yet"
        if any(r.get("left_running") for r in rows) and not unverified:
            return ("ferry can't tell whether that run still goes on, on the machine of the copy that started it; "
                    "use --unverified REASON only after checking there and on the hosts")
        if any(self.job_deadline(r) is None for r in rows) and not unverified:
            if any(r.get("pr") is None for r in rows):
                return ("the operator run has no job limit; its executor ran elsewhere and cannot be checked by ferry; "
                        "use --unverified REASON only after checking the old execution and hosts")
            from .executor import idle_barrier
            if not self.svc.settings.executor_socket:
                return ("the cut-off run has no job limit and no executor is configured to verify idle; "
                        "use --unverified REASON only after checking the old execution and hosts")
            if not idle_barrier(self.svc.settings.executor_socket):
                return ("the cut-off run has no job limit and the executor idle check did not confirm idle "
                        "(busy or unreachable); use --unverified REASON only after checking it yourself")
        return None

    @staticmethod
    def release_evidence(row):
        """Describe the persisted release gate without claiming that remote hosts are quiet."""
        evidence = row.get("evidence", "not checked by ferry")
        if evidence == "job limit passed" and row.get("unwatched"):
            evidence += ", but nothing enforced it after ferry ended: that Ansible itself ended wasn't checked"
        return f"{evidence}; ferry does not know whether tasks are still running on hosts"

    def release(self, row, who, reason, *, verified=True, evidence=None):
        # A legacy operator deadline is not execution evidence, even if a caller omits
        # the verification flag. Explicit trusted late-result evidence remains separate.
        if row.get("pr") is None and evidence is None:
            verified = False
        audit_id = row.get("audit_id")
        if not audit_id and getattr(self.svc, "audit", None) is not None:
            from .audit import new_run_id
            audit_id = new_run_id(self.svc.clock())
        entry = {**row, "release_id": uuid.uuid4().hex, "who": who, "at": self.svc.clock(), "reason": reason,
                 "verified": verified, "audit_id": audit_id, "unwatched": self.unwatched(row),
                 "evidence": evidence or ("not checked by ferry" if not verified else
                              "job limit passed" if self.job_deadline(row) is not None else "executor idle")}
        # Before the release: whatever happens in between, no plan from before it is applied after it.
        self.svc.state.safety_put("released", row["inventory"], {"inventory": row["inventory"], "at": entry["at"]})
        self.svc.state.block_release(row, entry)
        log.warning("inventory block released: inventory=%s run=%s who=%s evidence=%s reason=%s",
                    row["inventory"], row["run_id"], who, self.release_evidence(entry), reason)
        # The state transaction is authoritative. Audit outages never undo an accepted release.
        try:
            self.maintain()
        except Exception:
            log.warning("couldn't maintain release evidence for %s; retrying", row["run_id"], exc_info=True)
        return entry

    def maintain(self, *, closed=False):
        """Retry audit follow-ups and retire only evidence no safety decision still needs."""
        with self.mutex:
            needed = {r["run_id"] for kind in ("running", "block") for r in self.svc.state.safety_rows(kind)}
            unfinished = {r["id"] for r in self.svc.state.unfinished_jobs()}
            for row in self.svc.state.safety_rows("result"):
                if row["run_id"] not in needed and row.get("job") not in unfinished:
                    # Dispatch was retired and no quarantine needs this completion evidence.
                    self.svc.state.safety_drop("result", row["run_id"])
            audit = getattr(self.svc, "audit", None)
            if audit is not None:
                for row in self.svc.state.block_audit():
                    if row.get("audit_saved"):
                        continue
                    try:
                        audit_id = row.get("audit_id")
                        if not audit_id:
                            from .audit import new_run_id
                            audit_id = new_run_id(self.svc.clock())
                            row = {**row, "audit_id": audit_id}
                            self.svc.state.safety_put("release", row.get("release_id", row["run_id"]), row)
                        event_id = "inventory-release:" + row.get("release_id", row["run_id"])
                        if not self._followup_saved(audit, row):
                            verified = row.get("verified", False)
                            receipt = audit.store.add_followup(audit_id, dict(event_id=event_id, at=row["at"],
                                outcome="inventory_released", who=row["who"], reason=row.get("reason", ""),
                                verified=verified, cutoff_run=row["run_id"], code=row.get("code"), hosts=[], note=(
                                f"Inventory {row['inventory']}, cut-off run {row['run_id']}. Released by {row['who']}; "
                                f"{self.release_evidence(row)}; reason: {row.get('reason', '')}")))
                            if getattr(receipt, "stored", True) is False:
                                continue
                        self.svc.state.safety_put("release", row.get("release_id", row["run_id"]), {**row, "audit_saved": True})
                    except Exception:
                        log.warning("release follow-up for %s not stored; retrying", row["run_id"], exc_info=True)
                archived = sorted((r for r in self.svc.state.block_audit() if r.get("audit_saved")),
                                  key=lambda r: (r.get("at", 0), r["run_id"]), reverse=True)
                pending_status = {pending["row"]["run_id"] for pending in self.svc.state.safety_rows("late_status")}
                for row in archived[200:]:
                    if row["run_id"] in pending_status:
                        continue
                    # The immutable audit store has the explanation; retain the newest 200 locally.
                    try:
                        if self._followup_saved(audit, row):
                            self.svc.state.safety_drop("release", row.get("release_id", row["run_id"]))
                        else:
                            # A restored/replaced audit store may not have this old acknowledgement.
                            self.svc.state.safety_put("release", row.get("release_id", row["run_id"]), {**row, "audit_saved": False})
                    except Exception:
                        log.warning("release %s retained: audit archive could not be checked", row["run_id"], exc_info=True)
            if closed:
                self._retire_closed()

    @staticmethod
    def _followup_saved(audit, row):
        return any(f.get("intact") is True and f.get("storage_status", "stored") == "stored"
                   and f.get("event_id") == "inventory-release:" + row.get("release_id", row["run_id"])
                   and all(f.get(k) == row.get(k, False if k == "verified" else None)
                           for k in ("who", "at", "reason", "verified"))
                   for f in audit.store.followups(row["audit_id"]))

    def _retire_closed(self):
        invalidated = self.svc.state.safety_rows("invalidated")
        rows = self.svc.state.safety_rows("plan_hosts") + invalidated + self.svc.state.safety_rows("status_claim")
        protected = {r.get("pr") for kind in ("block", "running") for r in self.svc.state.safety_rows(kind)}
        protected.update(r.get("pr") for r in self.svc.state.unfinished_jobs()
                         if r.get("action") in ("plan", "apply"))
        protected.update(pending["row"].get("pr") for pending in self.svc.state.safety_rows("late_status"))
        for change in sorted({r["pr"] for r in rows if r.get("pr")} - protected):
            try:
                if self.svc.vcs.get_change_request(change).open:
                    continue
                cut_off = sorted({r["inventory"] for r in invalidated if r.get("pr") == change})
                # Only a change with a cut-off apply needs the comment below: it replaces the rows that keep
                # its old plans invalid. The hosts of a plan are only named in a refusal, so they just go.
                notes = self.svc._own_notes(change) if cut_off else []
                if notes is None:
                    continue
                for inventory in cut_off:
                    markers = [render.trusted_marker(n.body, self.svc.marker_key()) for n in notes]
                    latest = next((m for m in reversed(markers) if m and m[0] in ("plan", "unlock")
                                   and m[1].get("inventory") == inventory), None)
                    if latest is None or latest[0] != "unlock":
                        self.svc.vcs.post_note(change, "This change is closed; re-plan if it is reopened.\n\n" +
                            render.marker("unlock", dict(inventory=inventory, at=self.svc.clock(), user="ferry"),
                                          self.svc.marker_key()))
                # A durable signed unlock now rejects every earlier plan, including after reopen.
                # No running row or block of this change remains to need host or cutoff details.
                self.svc.state.safety_drop_change("plan_hosts", change)
                self.svc.state.safety_drop_change("invalidated", change)
                self.svc.state.safety_drop_change("status_claim", change)
            except Exception:
                log.warning("closed-change safety evidence for #%s retained; retrying", change, exc_info=True)

    @staticmethod
    def certificate_note(rows):
        notes = []
        for row in rows:
            end = row.get("certificate_expires_at")
            if end is None:
                continue
            try:
                until = datetime.fromtimestamp(end, timezone.utc).isoformat()
            except (ValueError, OverflowError, OSError):
                until = str(end)
            notes.append(f"the run's certificate is valid until {until}")
        return "; ".join(dict.fromkeys(notes))

    def compact_result(self, row, *, strict=False):
        """Read signed immutable execution evidence, never trust an unsigned outer body."""
        persistence = getattr(self.svc.state, "persistence", None)
        if not persistence or not re.fullmatch("[A-Za-z0-9_-]+", row["run_id"]):
            return None  # an id with an inventory's name in it (a dot, a slash) names no object: nothing was dispatched
        from .s3state import Away
        try:
            remote = persistence.remote.read_run(row["run_id"])
            payload = json.loads(remote.body) if remote else {}
            kind, marker = render.trusted_marker(payload.get("marker", ""), self.svc.marker_key()) or (None, {})
        except Away:
            if strict:
                raise
            return None
        except (ValueError, TypeError, AttributeError):
            return None
        if (kind != "apply" or not all(marker.get(k) == row.get(k)
                for k in ("run_id", "job", "inventory", "sha"))
                or not isinstance(marker.get("ok"), bool) or not isinstance(marker.get("ended"), bool)):
            return None
        return {**marker, "marker": payload["marker"]}

    def recover(self, *, startup=False):
        """Recover dispatch evidence at admission; scan pre-tracking jobs only at startup."""
        with self.mutex:
            if startup:
                if getattr(self.svc.state, "persistence", None):
                    self._take_over()
                for row in self.svc.state.blocks():
                    if not isinstance(row.get("code"), str) or not re.fullmatch("[0-9a-f]{8}", row["code"]):
                        self.svc.state.block_put({**row, "code": self._new_code(row)})
            results = {r["run_id"]: r for r in self.svc.state.safety_rows("result")}
            for row in self.svc.state.safety_rows("running"):
                if row["run_id"] not in self.active:
                    result = results.get(row["run_id"], {})
                    compact = self.compact_result(row)
                    if compact:
                        result = {**row, **compact}
                        self.svc.state.safety_put("result", row["run_id"], result)
                        self._merge_deferred(row, {**compact, "audit": {"id": row.get("audit_id")}})
                    if (all(result.get(k) == row.get(k) for k in ("run_id", "inventory", "sha", "job"))
                            and isinstance(result.get("ok"), bool) and result.get("ended", not result.get("killed_at_limit", True)) is True):
                        self.svc.state.safety_drop("running", row["run_id"])
                        continue
                    if not any(b["run_id"] == row["run_id"] for b in self.svc.state.blocks()):
                        self.put(row, "ferry ended while it ran")
            # Old state predates per-dispatch records. A bare running apply could have reached any
            # configured inventory; inability to read that set must keep admission closed.
            for job in self.svc.state.unfinished_jobs() if startup else ():
                if job["action"] != "apply" or job["result"] != "running" or job.get("apply_tracked"):
                    continue
                inventories = [job["inventory"]] if job["inventory"] else None
                if inventories is None:
                    cfg = self.svc._default_config()
                    if cfg is None:
                        raise RuntimeError("cannot recover the inventories of an unfinished apply")
                    inventories = [i.name for i in cfg.inventories]
                for inventory in inventories:
                    notes = self.svc._own_notes(job["pr"]) if job.get("pr") else None
                    # Legacy successful signed results predate run ids. They establish that this
                    # inventory finished, but are never used to lift an already persisted block.
                    if any(kind == "apply" and m.get("job") == job["id"]
                           and m.get("inventory") == inventory and m.get("ok") is True
                           and not m.get("killed_at_limit") and str(m.get("sha", "")).startswith(job["sha"] or "!")
                           for n in notes or [] for kind, m in [render.trusted_marker(n.body, self.svc.marker_key()) or (None, {})]):
                        continue
                    rid = f"legacy-job-{job['id']}-{inventory}"
                    if any(b["run_id"] == rid for b in self.svc.state.blocks()):
                        continue
                    self.put(dict(run_id=rid, job=job["id"], pr=job["pr"], sha=job["sha"],
                                  inventory=inventory, hosts=[], started=job["started"], deadline=None),
                             "ferry ended while it ran")
                try:
                    self.svc.state.update_job(job["id"], {"apply_tracked": True})
                except Exception:
                    # The independent block is already durable. A history update must not stop
                    # acknowledgement recovery from telling the change once, then retrying.
                    log.warning("couldn't mark legacy apply %s recovered; its block is saved", job["id"])
            self.maintain()

    def reconcile(self):
        """Only an exact signed result from ferry's account may remove a quarantine."""
        with self.mutex:
            for row in self.svc.state.blocks():
                named = {"playbook": row["playbook"]} if row.get("playbook") else {}
                compact = self.compact_result(row)
                if compact and compact["ok"] is True and compact["ended"] is True:
                    compact = {**compact, **named}
                    self._merge_deferred(row, {**compact, "audit": {"id": row.get("audit_id")}})
                    self.svc.queue_late_status(row, compact)
                    self.release(row, "ferry", "clean trusted late dispatch result", evidence="clean trusted late result")
                    continue
                audit = getattr(self.svc, "audit", None)
                late = getattr(audit.store, "late_result", None) if audit else None
                record = late(row["audit_id"]) if late and row.get("audit_id") else None
                evidence = (record or {}).get("execution") or {}
                result = (record or {}).get("result") or {}
                if (record and all(evidence.get(k) == row.get(k) for k in ("run_id", "job", "inventory", "sha"))
                        and result.get("clean") is True and result.get("ended") is True):
                    evidence = {**evidence, **named}
                    self._merge_deferred(row, {**evidence, "ok": True, "at": record.get("at"),
                                              "deferred": record.get("deferred") or {},
                                              "audit": {"id": record["id"]}})
                    self.svc.queue_late_status(row, {**evidence, "ok": True, "ended": True,
                        "at": record.get("at") or row.get("started") or self.svc.clock(),
                        "user": record.get("user") or "ferry"})
                    self.release(row, "ferry", "clean trusted late audit result", evidence="clean trusted late result")
                    continue
                if not row.get("pr") or not row.get("job"):
                    continue
                notes = self.svc._own_notes(row["pr"])
                for note in notes or []:
                    kind, marker = render.trusted_marker(note.body, self.svc.marker_key()) or (None, {})
                    matches = (kind == "apply" and marker.get("run_id") == row["run_id"]
                            and marker.get("job") == row["job"]
                            and marker.get("inventory") == row["inventory"]
                            and marker.get("sha") == row["sha"])
                    if not matches:
                        continue
                    self._merge_deferred(row, marker)
                    if (marker.get("ok") is True and marker.get("ended", marker.get("killed_at_limit") is False) is True
                            and marker.get("unsaved") is None):
                        if (marker.get("audit") or {}).get("id") and not row.get("audit_id"):
                            row = {**row, "audit_id": marker["audit"]["id"]}
                            self.svc.state.block_put(row)
                        self.svc.queue_late_status(row, {**marker, **named})
                        self.release(row, "ferry", "clean trusted late result", evidence="clean trusted late result")
                        log.info("inventory block cleared by clean result: inventory=%s run=%s",
                                 row["inventory"], row["run_id"])
                        break

    def _merge_deferred(self, row, marker):
        if row.get("playbook") or marker.get("playbook"):
            return  # catch-up runs one playbook per inventory; named projects have none (#191)
        inventory = row["inventory"]
        at = marker.get("at") or row.get("started") or self.svc.clock()
        deferred = marker.get("deferred") or {}
        hosts = set(deferred) | set(marker.get("skipped_deferred") or [])
        existing = {r["host"]: r for r in self.svc.state.defer_rows(inventory)}
        history = (self.svc.state.applied_get(inventory) or {}).get("history") or []
        newer = any(h.get("at", 0) > at and h.get("sha") != row["sha"] for h in history)
        for host in sorted(hosts):
            # A late old result never replaces newer work or resets a waiting host's clock.
            if newer or host in existing:
                continue
            detail = deferred.get(host) or {}
            self.svc.state.defer_put(dict(inventory=inventory, host=host, pr=row["pr"], sha=row["sha"],
                run_id=(marker.get("audit") or {}).get("id"), reasons=detail.get("reasons") or [],
                until=detail.get("until"), since=at, state="merge", next_check=self.svc.clock(), checks=0))
        if marker.get("ok") is True:
            tree = marker.get("tree")
            tree = tree if isinstance(tree, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tree) else None
            matching = next((h for h in history if h.get("sha") == row["sha"]), None)
            if matching is None:
                history.append(dict(sha=row["sha"], pr=row["pr"], at=at, tree=tree))
            elif tree and not matching.get("tree"):
                matching["tree"] = tree
            history.sort(key=lambda h: h.get("at", 0), reverse=True)
            self.svc.state.applied_put(inventory, {"history": history[:20]})

    def plan_refusal(self, change, inventory, plan):
        for row in self.svc.state.safety_rows("invalidated"):
            if row["inventory"] != inventory or row["pr"] != change:
                continue
            job = plan.get("job")
            old_job = row.get("job")
            if isinstance(job, int) and isinstance(old_job, int):
                if job > old_job:
                    continue
            elif plan.get("at", 0) > (row.get("started") or 0):
                continue
            return "the plan predates a cut-off apply: re-run the plan"
        for row in self.svc.state.safety_rows("released"):
            # Made while the inventory was blocked: a task of the cut-off run may have changed hosts since.
            if row["inventory"] == inventory and plan.get("at", 0) <= row["at"]:
                return "the plan was made before the inventory's block was released: re-run the plan"
        return None

    def refusal(self, inventory):
        self.recover()
        self.reconcile()
        rows = [r for r in self.svc.state.blocks() if r["inventory"] == inventory]
        if not rows:
            return None
        extra = max(len(rows) - 8, 0)
        rows = rows[:8]
        details = []
        for row in rows:
            names = row.get("hosts", [])
            hosts = ", ".join(render.inline(h[:64]) for h in names[:6]) or "unknown"
            if len(names) > 6:
                hosts += f" (+{len(names) - 6} more)"
            details.append(f"block {render.inline(row.get('code', 'CODE'))}, run {render.inline(row['run_id'])} (hosts: {hosts})")
        certificate = self.certificate_note(rows)
        commands = [(f"ferry run --release {inventory} --code {row.get('code', 'CODE')} --reason TEXT"
                     + (" --unverified" if row.get("pr") is None else ""))
                    if getattr(self.svc.settings, "mode", "webhook") == "run-only" else
                    f"/ferry release {inventory} {row.get('code', 'CODE')} "
                    + ("--unverified " if row.get("pr") is None else "") + "REASON" for row in rows]
        cut_off = " and a cut-off ".join(sorted({LEFT_RUNNING.get(row.get("left_running"), "apply") for row in rows}))
        # A cut-off apply can leave a host half changed. What ran in check mode hardly can: people who read the
        # same words for both get used to releasing without a look.
        checks = sorted({LEFT_RUNNING[row["left_running"]] for row in rows if row.get("left_running")})
        advice = "Tasks may still be running on hosts. Check the hosts, then"
        if checks:
            report = ", and through its report" if "drift run" in checks else ""
            why = (f"The {' and the '.join(checks)} ran in check mode, which changes nothing on hosts except through "
                   f"tasks with `check_mode: false`{report}. Check that no ansible-playbook of it is left on the machine "
                   "of the ferry that started it")
            advice = f"{why}, then" if len(rows) == sum(1 for row in rows if row.get("left_running")) else (
                f"{why}. The apply may have left hosts half changed, and its tasks may still be running there. "
                "Check the hosts, then")
        release = "uses " + " or ".join(f"`{command}`" for command in commands)
        return Why("inventory_blocked",
                   f"inventory {render.inline(inventory)} is blocked after a cut-off {cut_off}: " + "; ".join(details)
                   + f". {advice} a person with apply access {release} after any recorded service job limit has passed."
                   + (f" {extra} more blocks are listed in /jobs." if extra else "")
                   + (" ferry ended before that run did, and without an executor nothing else enforces the job limit: check"
                      " the machine it ran on for ansible-playbook too." if any(self.unwatched(r) for r in rows) else "")
                   + (f" Note: {certificate}." if certificate else ""))

    @contextmanager
    def execution(self, inventory, sha, change, hosts, *, job=None, audit_id=None, certificate_expires_at=None,
                  playbook=None, extra_vars=None):
        with self.mutex:
            why = self.refusal(inventory)
            if why:
                raise RuntimeError(why)
            now = self.svc.clock()
            limit = self.svc.settings.job_timeout_minutes * 60
            if not hosts:
                for plan in self.svc.state.safety_rows("plan_hosts"):
                    if (plan["inventory"] == inventory and plan["sha"] == sha and plan["pr"] == change
                            and plan.get("playbook") == playbook):
                        hosts = plan["hosts"]
                        break
            row = dict(run_id=uuid.uuid4().hex, inventory=inventory, sha=sha, pr=change,
                       job=job.id if job else None, hosts=hosts, started=now,
                       deadline=now + limit if limit > 0 else None, audit_id=audit_id,
                       certificate_expires_at=certificate_expires_at,
                       executor=bool(self.svc.settings.executor_socket),
                       **({"playbook": playbook} if playbook else {}),
                       **({"extra_vars": extra_vars} if extra_vars is not None else {}))
            # This save must succeed before the runner can dispatch even one task.
            persistence = getattr(self.svc.state, "persistence", None)
            try:
                self.svc.state.safety_put("running", row["run_id"], row)
            except Exception as error:
                from .s3state import Away
                if not isinstance(error, Away):
                    raise
                # Written here, not confirmed in S3: take it back, or the next recovery takes it for a run that
                # was cut off. If S3 has it after all and this copy dies now, the next one blocks, to be safe.
                persistence.local.refused_start = True
                self.svc.state.safety_drop("running", row["run_id"])
                raise RunNotStarted(Why("state_not_saved", "ferry couldn't save its state")) from error
            self.active.add(row["run_id"])
        def record_result(result):
            if outcome.get("recorded"):
                return
            outcome["result"] = result
            persistence = getattr(self.svc.state, "persistence", None)
            # One S3 snapshot contains the block, ending and running-row retirement.
            transaction = persistence.mutation() if persistence else nullcontext()
            # Recovery, release and completion all acquire inventory before persistence.
            with self.mutex, transaction:
                reason = finished_block_reason(ended=result.ended_by_itself, timed_out=result.timed_out)
                if reason:
                    self.put({**row, "hosts": sorted(result.hosts) or hosts}, reason)
                    outcome["blocked"] = True
                self.svc.state.safety_put("result", row["run_id"],
                    {**row, "ok": result.clean, "killed_at_limit": result.timed_out,
                     "ended": result.ended_by_itself, "deferred": result.deferred,
                     "finished": self.svc.clock()})
                if persistence:
                    self._merge_deferred(row, {"ok": result.clean, "at": self.svc.clock(),
                        "deferred": result.deferred, "audit": {"id": row.get("audit_id")}})
                self.svc.state.safety_drop("running", row["run_id"])
            outcome["recorded"] = True

        outcome = {"run_id": row["run_id"], "record_result": record_result, "audit_id": audit_id, "job": row["job"]}
        try:
            try:
                yield outcome
            except RunNotStarted:
                # This typed refusal proves no Popen occurred; no remote work can outlive it.
                self.svc.state.safety_drop("running", row["run_id"])
                raise
            except BaseException:
                if "result" not in outcome:
                    self.put(row, "ferry ended while it ran")
                raise
            else:
                if not outcome.get("recorded"):
                    # Compatibility with callers that populate the context's result directly.
                    record_result(outcome["result"])
        finally:
            with self.mutex:
                self.active.discard(row["run_id"])
                self.maintain()
