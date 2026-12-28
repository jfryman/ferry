"""Inventory quarantine after an apply whose remote effects may still be running."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import re
import threading
import uuid

from . import render

log = logging.getLogger(__name__)


class InventoryBlocks:
    def __init__(self, service):
        self.svc = service
        self.active = set()
        self.mutex = threading.RLock()

    def put(self, row, reason):
        row = {**row, "reason": reason, "at": self.svc.clock()}
        if row.get("pr"):
            # Recovery order need not be chronological. Keep every cut-off's evidence so an
            # older run cannot overwrite a newer run's invalidation of the same change's plan.
            self.svc.state.safety_put("invalidated", f"{row['inventory']}:{row['pr']}:{row['run_id']}",
                                      {k: row.get(k) for k in ("inventory", "pr", "job", "started")})
        self.svc.state.block_put(row)
        log.warning("inventory blocked: inventory=%s run=%s job=%s reason=%s hosts=%s",
                    row["inventory"], row["run_id"], row.get("job"), reason, row.get("hosts"))

    def planned(self, inventory, sha, change, hosts):
        # Host evidence belongs in private state, not an unbounded signed comment marker.
        self.svc.state.safety_put("plan_hosts", f"{inventory}:{change}",
                                  dict(inventory=inventory, sha=sha, pr=change, hosts=hosts))

    def recover(self):
        """Called before admission, including operator-only service startup."""
        with self.mutex:
            results = {r["run_id"]: r for r in self.svc.state.safety_rows("result")}
            for row in self.svc.state.safety_rows("running"):
                if row["run_id"] not in self.active:
                    result = results.get(row["run_id"], {})
                    if (all(result.get(k) == row.get(k) for k in ("run_id", "inventory", "sha", "job"))
                            and isinstance(result.get("ok"), bool)):
                        self.svc.state.safety_drop("running", row["run_id"])
                        continue
                    if not any(b["run_id"] == row["run_id"] for b in self.svc.state.blocks()):
                        self.put(row, "ferry ended while it ran")
            # Old state predates per-dispatch records. A bare running apply could have reached any
            # configured inventory; inability to read that set must keep admission closed.
            for job in self.svc.state.unfinished_jobs():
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

    def reconcile(self):
        """Only an exact signed result from ferry's account may remove a quarantine."""
        with self.mutex:
            for row in self.svc.state.blocks():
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
                    if (marker.get("ok") is True and marker.get("killed_at_limit") is False
                            and marker.get("unsaved") is None):
                        self.svc.state.block_release(row, {**row, "who": "ferry", "at": self.svc.clock(),
                                                          "reason": "clean trusted late result"})
                        log.info("inventory block cleared by clean result: inventory=%s run=%s",
                                 row["inventory"], row["run_id"])
                        break

    def _merge_deferred(self, row, marker):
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
        return None

    def refusal(self, inventory):
        self.recover()
        self.reconcile()
        rows = [r for r in self.svc.state.blocks() if r["inventory"] == inventory]
        if not rows:
            return None
        details = []
        for row in rows:
            hosts = ", ".join(render.inline(h) for h in row.get("hosts", [])) or "unknown"
            details.append(f"run {render.inline(row['run_id'])} (hosts: {hosts})")
        return (f"inventory {render.inline(inventory)} is blocked after a cut-off apply: " + "; ".join(details)
                + f". Check the hosts, then a person with apply access comments "
                  f"`/ferry release {inventory} REASON` on an open change after the run's job limit.")

    @contextmanager
    def execution(self, inventory, sha, change, hosts, *, job=None):
        with self.mutex:
            why = self.refusal(inventory)
            if why:
                raise RuntimeError(why)
            now = self.svc.clock()
            limit = self.svc.settings.job_timeout_minutes * 60
            if not hosts:
                for plan in self.svc.state.safety_rows("plan_hosts"):
                    if plan["inventory"] == inventory and plan["sha"] == sha and plan["pr"] == change:
                        hosts = plan["hosts"]
                        break
            row = dict(run_id=uuid.uuid4().hex, inventory=inventory, sha=sha, pr=change,
                       job=job.id if job else None, hosts=hosts, started=now,
                       deadline=now + limit if limit > 0 else None)
            if job and job.id:
                self.svc.state.update_job(job.id, {"apply_tracked": True})
            # This save must succeed before the runner can dispatch even one task.
            self.svc.state.safety_put("running", row["run_id"], row)
            self.active.add(row["run_id"])
        def record_result(result):
            outcome["result"] = result
            if result.timed_out:
                self.put({**row, "hosts": sorted(result.hosts) or hosts}, "killed at the job limit")

        outcome = {"run_id": row["run_id"], "record_result": record_result}
        try:
            try:
                yield outcome
            except BaseException:
                if "result" not in outcome:
                    self.put(row, "ferry ended while it ran")
                raise
            else:
                result = outcome["result"]
                if result.timed_out:
                    self.put({**row, "hosts": sorted(result.hosts) or hosts}, "killed at the job limit")
                # Keep authoritative completion evidence before retiring running evidence. This is
                # also the result source for catch-up, which need not have a code-host comment.
                self.svc.state.safety_put("result", row["run_id"],
                    {**row, "ok": result.clean, "killed_at_limit": result.timed_out,
                     "deferred": result.deferred, "finished": self.svc.clock()})
                self.svc.state.safety_drop("running", row["run_id"])
        finally:
            with self.mutex:
                self.active.discard(row["run_id"])
