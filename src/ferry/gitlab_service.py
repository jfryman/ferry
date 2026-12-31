"""ferry serve for GitLab: GitLab's webhook intake in front of the shared service.

Only the fast path differs from GitHub (service.Service): how a webhook is authenticated, deduped
and turned into a Job. The queue, the worker, the workspace and the engine are the same code.

Events (one project webhook, "Merge request events" + "Comments", with a secret token):
  Merge Request Hook  open / reopen / update with new commits / draft -> ready   plan (plan rule)
  Merge Request Hook  close / merge                                            release the MR's locks
  Note Hook on an MR  "/ferry plan [inventory] [--sha C] [--limit P]"           plan, if the author may
  Note Hook on an MR  "/ferry apply [inventory] [--sha C]"                      apply (the engine checks every gate)

Notes are pinned to the MR head the commenter saw: the hook's merge_request.last_commit must still be
the head, and that head's diff version must predate the note (or `--sha` names it).

GitLab doesn't sign the body: it sends the secret itself in X-Gitlab-Token, compared here in
constant time. Keep SSL verification on in the webhook so the secret only travels over TLS.
Deliveries are deduped on Idempotency-Key (stable across GitLab's retries), else X-Gitlab-Event-UUID,
and on a digest of the body, in the state file (so across restarts too). Events whose own timestamps
(the note's created_at/updated_at, the MR's updated_at) are older than max_event_age_minutes are refused.

Plan rule as on GitHub, with Developer+ for "write access": the MR author's Developer access decides
auto-plan; anyone else's MR waits for `/ferry plan` from a Developer. Draft and fork MRs (source
project != target project) aren't planned automatically.
"""

from __future__ import annotations

import hmac
import json
import logging
import threading
import time
from concurrent.futures import Future

from .service import Job, Service, _valid_id, parse_time
from .webhook import classify_command, command_groups, command_options

log = logging.getLogger("ferry.gitlab_service")

MR_PLAN_ACTIONS = {"open", "reopen"}
MR_CLOSE_ACTIONS = {"close", "merge"}


def verify_token(secret: bytes, header: str | None) -> bool:
    """X-Gitlab-Token must equal the webhook secret (constant-time compare)."""
    if not header or not secret:
        return False
    return hmac.compare_digest(header.encode(), secret)


def _became_ready(changes: dict) -> bool:
    for key in ("draft", "work_in_progress"):
        c = changes.get(key) or {}
        if c.get("previous") and not c.get("current"):
            return True
    return False


class AccessUnavailable(Exception):
    pass


class GitLabService(Service):
    access_timeout = 4.0

    def __post_init__(self):
        super().__post_init__()
        self._checks = threading.BoundedSemaphore(self.settings.max_connections)

    def _check(self, lookup, *args):
        """One deadline across all access reads. Late results cannot enqueue or post."""
        remaining = self._intake.deadline - time.monotonic()
        if remaining <= 0 or not self._checks.acquire(blocking=False):
            raise AccessUnavailable
        future = Future()

        def read():
            try:
                future.set_result(lookup(*args))
            except Exception as exc:
                future.set_exception(exc)
            finally:
                self._checks.release()

        try:
            threading.Thread(target=read, daemon=True).start()
        except RuntimeError as exc:
            self._checks.release()
            raise AccessUnavailable from exc
        try:
            return future.result(timeout=remaining)
        except Exception as exc:
            raise AccessUnavailable from exc

    def _answer(self, text="received"):
        respond = getattr(self._intake, "respond", None)
        if respond:
            self._intake.respond = None
            respond(202, text)

    def _accept(self, iid, dispatch):
        if self.jobs.full():
            return 503, "queue full, try again later"
        early = getattr(self._intake, "respond", None)
        self._answer()
        try:
            result = dispatch()
        except Exception as exc:
            if not early:
                raise
            self._intake.failed = True  # answered long ago, but the same event may come again (#195)
            log.warning("post-response intake failed for !%s (%s)", iid, type(exc).__name__)
            self._tell(iid, "ferry could not confirm the request. Check job history before retrying.")
            return 202, "intake failed"
        if early and result[0] >= 500:
            why = "is stopping" if self.stopping.is_set() else "queue full"
            self._tell(iid, f"ferry {why}. Nothing queued; comment again in a few minutes.")
        return result

    def _tell(self, iid, text):
        """After the answer a note is all that's left; without it, the log and the reject metric."""
        try:
            self.vcs.post_note(iid, text)
        except Exception as exc:
            log.warning("couldn't tell !%s that its request didn't run (%s)", iid, type(exc).__name__)

    noun = "MR"
    vcs_kind = "gitlab"
    access = "Developer access"

    def handle_request(self, headers, body: bytes) -> tuple[int, str]:
        delivery = headers.get("Idempotency-Key") or headers.get("X-Gitlab-Event-UUID") or ""
        return self.handle(headers.get("X-Gitlab-Event", ""), delivery, headers.get("X-Gitlab-Token"), body)

    def handle(self, event: str, delivery: str, token: str | None, body: bytes) -> tuple[int, str]:
        if not verify_token(self.secret, token):
            return 401, "bad token"
        return self._deduped(delivery, body, lambda: self._dispatch(event, delivery, body))

    def _dispatch(self, event: str, delivery: str, body: bytes) -> tuple[int, str]:
        try:
            payload = json.loads(body)
        except ValueError:
            return 400, "bad json"
        if not isinstance(payload, dict) or not self._our_project(payload.get("project") or {}):
            return 202, "not this service's project"
        self._intake.deadline = time.monotonic() + self.access_timeout
        try:
            return self._route(event, payload, delivery)
        except AccessUnavailable:
            mr = payload["object_attributes"]  # nobody commented: say what is missing, and how to get it
            sha = str((mr.get("last_commit") or {}).get("id") or "")[:12]
            return self._refuse_access(int(mr["iid"]), (
                f"ferry didn't start the automatic plan{f' of `{sha}`' if sha else ''}: GitLab didn't confirm "
                "in time who may run it. Comment `/ferry plan` to plan it."))

    def _refuse_access(self, iid, note=""):
        self._intake.failed = True  # nothing queued: the same event may come again (#195)
        reason = "refused: access check timed out or unavailable"
        self._answer(reason)
        self._tell(iid, note or f"ferry {reason}. Nothing queued; comment again later.")
        return 202, reason

    def _route(self, event, payload, delivery):
        if event == "Merge Request Hook":
            return self._on_merge_request(payload, delivery)
        if event == "Note Hook":
            return self._on_note(payload, delivery)
        return 202, f"ignored event {event}"

    def _our_project(self, project: dict) -> bool:
        path = str(project.get("path_with_namespace") or "")
        if path and path.lower() == self.settings.repo.lower():
            return True
        pid = self.settings.project_id
        return bool(pid) and str(project.get("id")) == str(pid)

    def _scan_event(self, row, *, closed):
        from datetime import datetime, timezone
        attrs = dict(row, action="close" if closed else "update", oldrev="unknown",
                     last_commit={"id": row.get("sha", "")},
                     updated_at=datetime.fromtimestamp(self.clock(), timezone.utc).isoformat())
        self._intake.deadline = time.monotonic() + self.access_timeout
        return self._on_merge_request(dict(object_attributes=attrs, _scan=True), "recovery-scan")

    def _on_merge_request(self, p: dict, delivery: str) -> tuple[int, str]:
        mr = p["object_attributes"]
        track = getattr(self.state, "persistence", None) and not self._stale(mr.get("updated_at"))
        if track:
            self._saw_change(int(mr["iid"]), (mr.get("last_commit") or {}).get("id", ""), True, pending=True)
        result = self._merge_request(p, delivery)
        if track:
            mr = p["object_attributes"]
            sha = (mr.get("last_commit") or {}).get("id", "")
            self.state.saw_head(int(mr["iid"]), sha, self.clock())
            self._saw_change(int(mr["iid"]), sha, mr.get("action") not in MR_CLOSE_ACTIONS or result[0] >= 500,
                             pending=result[0] >= 500)
        return result

    def _merge_request(self, p: dict, delivery: str) -> tuple[int, str]:
        mr = p.get("object_attributes") or {}
        action, iid = mr.get("action"), int(mr["iid"])
        # Every action, close included: a replayed close would release an open MR's locks.
        stale = self._stale(mr.get("updated_at"))
        if stale:
            return 202, stale
        sha = (mr.get("last_commit") or {}).get("id", "")
        if action in MR_CLOSE_ACTIONS:
            return self._accept(iid, lambda: self._enqueue(Job("unlock", iid, sha, delivery=delivery)))
        new_commits = action == "update" and bool(mr.get("oldrev"))
        if new_commits:  # whoever pushed: their approval of this MR won't count (#25)
            self.state.saw_pusher(iid, (p.get("user") or {}).get("username") or "", self.clock())
        if not (action in MR_PLAN_ACTIONS or new_commits or
                (action == "update" and _became_ready(p.get("changes") or {}))):
            return 202, f"ignored merge_request.{action}"
        if not self.switches()["autoplan"]:
            return 202, "autoplan disabled"
        if mr.get("draft") or mr.get("work_in_progress"):
            return 202, "draft: not planned"
        if mr.get("source_project_id") != mr.get("target_project_id"):
            return 202, "fork MRs are not planned"
        author, head, base = self._check(self.vcs.plan_identity, iid)
        sha = sha or head
        if not self._check(self.vcs.can_apply, author):
            self._answer("waiting for /ferry plan")
            self._say_waiting(iid, sha, author)
            return 202, "waiting for /ferry plan"
        if p.get("_scan") and not self._scan_access(iid):
            self._say_waiting(iid, sha, author, who="contributors without access")
            return 202, "waiting for /ferry plan"
        pusher = (p.get("user") or {}).get("username") or author
        if new_commits and pusher != author and not self._check(self.vcs.can_apply, pusher):
            self._answer("waiting for /ferry plan")
            self._say_waiting(iid, sha, pusher, who="pushes from users")
            return 202, "waiting for /ferry plan"
        job = Job("plan", iid, sha, author, delivery=delivery, base=base)
        return self._accept(iid, lambda: self._enqueue(job))

    def _on_note(self, p: dict, delivery: str) -> tuple[int, str]:
        note = p.get("object_attributes") or {}
        if note.get("noteable_type") != "MergeRequest" or note.get("action", "create") != "create" \
                or "merge_request" not in p:
            return 202, "not a new MR comment"
        user = (p.get("user") or {}).get("username", "")
        text = (note.get("note") or "").strip()
        parsed = classify_command(text)
        if parsed is None:  # only notes starting with /ferry are ferry's business
            return 202, "not a ferry command"
        kind, m = parsed
        stale = self._stale(note.get("created_at"), note.get("updated_at"))
        if stale:
            return 202, stale
        if not _valid_id(note.get("id")):
            return 400, "note id missing or malformed"
        project = (p.get("project") or {}).get("id") or self.settings.project_id or self.settings.repo.lower()
        iid = int(p["merge_request"]["iid"])

        def dispatch():
            try:
                return checked()
            except AccessUnavailable:
                return self._refuse_access(iid)

        def checked():
            if user == self._check(self.vcs.bot_username):
                return 202, "own comment"
            if kind in ("help", "bad"):
                self._answer()
                return self._on_other_command(iid, user, kind, m, text.splitlines()[0], delivery,
                                              comment_id=note["id"])
            if not self._check(self.vcs.can_apply, user):
                action = command_groups(m)[0] if kind == "run" else kind
                reason = f"{action} refused: no Developer access"
                self._answer(reason)
                self._say_refused(iid, f"`/ferry {action}` needs Developer access to this project; @{user} doesn't have it.")
                return 202, reason
            if kind == "run":
                return self._accept(iid, lambda: self._on_note_command(p, m, delivery))
            if kind == "release":
                return self._accept(iid, lambda: self._release_inventory(iid, user, m))
            return self._accept(iid, lambda: self._queue_unlock(iid, user, m, delivery, note["id"]))

        return self._once(self._comment_key("note", project, note["id"]), dispatch)

    def _on_note_command(self, p: dict, m, delivery: str) -> tuple[int, str]:
        note = p["object_attributes"]
        user = (p.get("user") or {}).get("username", "")
        iid = int(p["merge_request"]["iid"])
        action, inventory, named, limit = command_groups(m)
        opts = command_options(m)
        try:
            extra_vars = self._command_variables(action, opts)
        except ValueError as exc:
            self._say_refused(iid, str(exc))
            return 202, f"{action} refused: bad extra variables"
        tags, skip_tags = opts.get("tags"), opts.get("skip-tags")
        bad_tags = self._tags_refusal(action, tags, skip_tags)
        if bad_tags:
            self._say_refused(iid, bad_tags)
            return 202, f"{action} refused: bad tags"
        playbook = opts.get("playbook")
        bad_playbook = self._playbook_refusal(action, playbook)
        if bad_playbook:
            self.vcs.post_note(iid, bad_playbook)
            return 202, f"{action} refused: bad --playbook"
        bad_limit = self._limit_refusal(action, limit)
        if bad_limit:  # before anything else: costs nothing, and says why
            self._say_refused(iid, bad_limit)
            return 202, f"{action} refused: bad --limit"
        off = self._disabled(action)
        if off:
            self._say_refused(iid, f"`/ferry {action}` didn't run: {off}.")
            return 202, f"{action} refused: disabled"
        cr = self.vcs.get_change_request(iid)
        if not self._open_or_say(cr, action):
            return 202, f"{action} refused: {self.noun} is {cr.state}"
        # The hook carries the MR's head as GitLab saw it; the MR's diff versions say when it arrived.
        payload_head = ((p["merge_request"].get("last_commit") or {}).get("id")) or None
        sha = self._pin_head(cr, action, parse_time(note["created_at"]), named, payload_head)
        if sha is None:
            return 202, f"{action} refused: the head isn't the one commented on"
        return self._enqueue(Job(action, iid, sha, user, inventory, delivery, pinned=True,
                                 comment_id=note["id"], limit=limit, tags=tags, skip_tags=skip_tags,
                                 playbook=playbook, extra_vars=extra_vars),
                             change_url=cr.web_url)

    def _head_since(self, number: int, sha: str) -> float | None:
        try:
            return self.vcs.head_arrived_at(number, sha)
        except Exception:  # can't tell: refuse (the caller says why), never guess
            log.warning("!%s: couldn't read the MR's diff versions", number, exc_info=True)
            return None
