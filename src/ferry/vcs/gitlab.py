"""GitLab backend (REST v4, stdlib only).

Auth: a project access token with the api scope. The CI driver keeps its locks in tags, so its
token needs Maintainer (create/delete tags); the service keeps locks in SQLite, so Developer is
enough there (plus read_repository for the checkouts). CI_JOB_TOKEN can't post MR notes, so ferry
needs its own token (FERRY_GITLAB_TOKEN). `token` may be a callable returning the current token.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from typing import Callable

from .base import ChangeRequest, Note
from .retry import unpack

log = logging.getLogger("ferry.gitlab")

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@.*$", re.M)


class RebaseFailed(Exception):
    """GitLab's rebase didn't happen: a conflict (GitLab's own message), no permission, or a timeout."""

# detailed_merge_status values that mean "this MR could not be merged as it stands".
# unchecked / checking / preparing mean GitLab hasn't worked it out yet: refuse and let the user
# retry rather than apply on a guess (like GitHub's "unknown").
BLOCKING_MERGE_STATUS = {
    "unchecked",
    "checking",
    "preparing",
    "blocked_status",
    "broken_status",
    "conflict",
    "draft_status",
    "discussions_not_resolved",
    "need_rebase",
    "not_open",
    "requested_changes",
    "jira_association_missing",
    "merge_request_blocked",
    "security_policy_violations",
    "locked_paths",
    "locked_lfs_files",
}

# The MR's pipeline hasn't succeeded (yet). In the CI driver the apply job runs inside that pipeline,
# so it is necessarily still running: not a blocker there. The service runs outside CI, so there
# these block, as GitHub's required checks do (mergeable_state "blocked").
PIPELINE_MERGE_STATUS = {"ci_must_pass", "ci_still_running"}

Transport = Callable[[str, str, dict, bytes | None], tuple[int, bytes] | tuple[int, bytes, dict]]
Token = str | Callable[[], str]


class GitLabError(RuntimeError):
    def __init__(self, status: int, method: str, path: str, body: str, headers: dict | None = None):
        super().__init__(f"GitLab {method} {path} -> {status}: {body[:300]}")
        self.status = status
        self.headers = headers or {}


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes, dict]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


class GitLabClient:
    def __init__(self, api_url: str, token: Token, transport: Transport = urllib_transport):
        self.api_url = api_url.rstrip("/")
        self._token = token
        self._transport = transport

    def request(self, method: str, path: str, params: dict | None = None, data: dict | None = None):
        url = f"{self.api_url}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        token = self._token() if callable(self._token) else self._token
        headers = {"PRIVATE-TOKEN": token, "Accept": "application/json"}
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"
        status, raw, response_headers = unpack(self._transport(method, url, headers, body))
        if status >= 400:
            raise GitLabError(status, method, path, raw.decode(errors="replace"), response_headers)
        return json.loads(raw) if raw else None

    def upload(self, path: str, filename: str, content: bytes, content_type: str = "text/plain"):
        """multipart/form-data POST of one file (field `file`), e.g. the project uploads API."""
        boundary = "ferry-" + uuid.uuid4().hex
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename)[:100] or "file"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe}\"\r\n"
                f"Content-Type: {content_type}\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
        token = self._token() if callable(self._token) else self._token
        headers = {"PRIVATE-TOKEN": token, "Accept": "application/json",
                   "Content-Type": f"multipart/form-data; boundary={boundary}"}
        status, raw, response_headers = unpack(self._transport("POST", f"{self.api_url}{path}", headers, body))
        if status >= 400:
            raise GitLabError(status, "POST", path, raw.decode(errors="replace"), response_headers)
        return json.loads(raw) if raw else None

    def paged(self, path: str, params: dict | None = None, max_pages: int = 50) -> list:
        out = []
        for page in range(1, max_pages + 1):
            batch = self.request("GET", path, {**(params or {}), "per_page": 100, "page": page})
            out.extend(batch or [])
            if not batch or len(batch) < 100:
                break
        return out


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class GitLabBackend:
    """pipeline_blocks: treat a pending or failed MR pipeline as a merge blocker (the service; see
    PIPELINE_MERGE_STATUS). The CI driver leaves it off: its own job is part of that pipeline."""

    def __init__(self, client: GitLabClient, project: str | int, pipeline_blocks: bool = False,
                 own_status_prefix: str | None = None):
        """own_status_prefix: commit statuses ferry posts itself (#29, "ferry/"). They can't succeed
        before ferry applies, so they never make the pipeline a blocker for ferry's own apply."""
        self.client = client
        self.project = urllib.parse.quote(str(project), safe="")
        self.pipeline_blocks = pipeline_blocks
        self.own_status_prefix = own_status_prefix
        self._bot: str | None = None

    @property
    def _p(self) -> str:
        return f"/projects/{self.project}"

    def plan_identity(self, cr_id: int) -> tuple[str, str, str]:
        """The hook has only author_id. Don't fetch pipeline statuses for an access check."""
        mr = self.client.request("GET", f"{self._p}/merge_requests/{cr_id}")
        return mr["author"]["username"], mr["sha"], mr["target_branch"]

    def get_change_request(self, cr_id: int) -> ChangeRequest:
        mr = self.client.request("GET", f"{self._p}/merge_requests/{cr_id}")
        status = mr.get("detailed_merge_status") or mr.get("merge_status") or ""
        blocking = BLOCKING_MERGE_STATUS | (PIPELINE_MERGE_STATUS if self.pipeline_blocks else set())
        blocked = sorted({status} & blocking)
        if status in PIPELINE_MERGE_STATUS and status in blocked and self._only_own_statuses_pending(mr["sha"]):
            blocked.remove(status)
        return ChangeRequest(
            id=mr["iid"],
            head_sha=mr["sha"],
            source_branch=mr["source_branch"],
            target_branch=mr["target_branch"],
            author=mr["author"]["username"],
            state=mr["state"],
            draft=bool(mr.get("draft") or mr.get("work_in_progress")),
            has_conflicts=bool(mr.get("has_conflicts")),
            discussions_resolved=bool(mr.get("blocking_discussions_resolved", True)),
            merge_status=status,
            blocked_reasons=blocked,
            web_url=mr.get("web_url", ""),
            description=mr.get("description") or "",
        )

    def _only_own_statuses_pending(self, sha: str) -> bool:
        """Whether every commit status on sha that isn't ferry's own has passed (then a pipeline
        blocker is only ferry's own pending or failed status). Unreadable: False (keep the blocker)."""
        if not self.own_status_prefix:
            return False
        try:
            statuses = self.client.paged(f"{self._p}/repository/commits/{sha}/statuses")
        except GitLabError:
            log.warning("couldn't read the commit statuses of %s; keeping the pipeline blocker", sha[:8])
            return False
        bot = self.bot_username()
        # Ferry's own: its name prefix *and* posted by ferry's account (anyone with Developer can post
        # a status named ferry/...; that one counts like any other).
        others = [st for st in statuses
                  if not (str(st.get("name", "")).startswith(self.own_status_prefix)
                          and (st.get("author") or {}).get("username") == bot)]
        return all(st.get("status") in ("success", "skipped") for st in others)

    def set_status(self, sha: str, name: str, state: str, description: str, url: str | None = None) -> None:
        """An external commit status (Developer can post). GitLab refuses a "transition" to the state a
        status is already in (400); that is not an error here."""
        data = {"state": {"failure": "failed", "error": "failed"}.get(state, state), "name": name,
                "description": description[:140]}
        if url:
            data["target_url"] = url
        try:
            self.client.request("POST", f"{self._p}/statuses/{sha}", data=data)
        except GitLabError as e:
            if e.status == 400 and "Cannot transition" in str(e):
                return
            raise

    def merge_rule_blockers(self, cr: ChangeRequest) -> list[str]:
        return []  # GitLab's detailed_merge_status already reports its rules in blocked_reasons

    def behind_by(self, cr: ChangeRequest) -> int:
        """GitLab's diverged_commits_count: commits on the target branch the MR doesn't have."""
        mr = self.client.request("GET", f"{self._p}/merge_requests/{cr.id}",
                                 {"include_diverged_commits_count": "true"}) or {}
        n = mr.get("diverged_commits_count")
        if not isinstance(n, int):
            raise ValueError("GitLab didn't report diverged_commits_count for the MR")
        if mr.get("sha") != cr.head_sha:
            raise ValueError("the MR head moved while ferry was checking")
        return n

    def contributors(self, cr: ChangeRequest) -> set[str]:
        """Who pushed to the MR's source branch: GitLab's project push events, which GitLab records
        itself (commit author fields are whatever the committer typed). From a week before the MR
        was opened, so pushes that made the branch count too. The MR author is always included."""
        mr = self.client.request("GET", f"{self._p}/merge_requests/{cr.id}") or {}
        created = mr.get("created_at")
        params = {"action": "pushed"}
        if created:
            params["after"] = (_ts(created) - timedelta(days=8)).date().isoformat()
        out = {cr.author}
        for ev in self.client.paged(f"{self._p}/events", params):
            push = ev.get("push_data") or {}
            if push.get("ref_type") == "branch" and push.get("ref") == cr.source_branch:
                user = (ev.get("author") or {}).get("username") or ev.get("author_username")
                if user:
                    out.add(user)
        return out

    def changed_files(self, cr_id: int) -> list[str]:
        files: set[str] = set()
        for d in self.client.paged(f"{self._p}/merge_requests/{cr_id}/diffs"):
            for key in ("old_path", "new_path"):
                if d.get(key):
                    files.add(d[key])
        return sorted(files)

    def approvers(self, cr_id: int, same_diff: bool = False) -> list[str]:
        """Users who approved the MR's current head.

        GitLab doesn't record which commit an approval was for. With `approved_at` (newer GitLab),
        an approval counts if it was given at or after the current head arrived (the created_at of
        the MR diff version whose head_commit_sha is the MR's sha). Without it, approvals count only
        if the project resets approvals on push (then any remaining approval is for the head);
        otherwise none count, because an approval of an older commit would look the same.

        same_diff (apply.keep_approval_on_same_diff): an older approval also counts when the diff
        version that was the head when it was given has the same diff as the current head's version
        (`same_diff_versions`): a pure rebase. Needs `approved_at`; anything unreadable counts none.
        """
        sha = self.client.request("GET", f"{self._p}/merge_requests/{cr_id}")["sha"]
        data = self.client.request("GET", f"{self._p}/merge_requests/{cr_id}/approvals") or {}
        approved = [a for a in data.get("approved_by") or [] if a.get("user")]
        if not approved:
            return []
        if all(a.get("approved_at") for a in approved):
            return self._approved_since(cr_id, sha, approved, same_diff)
        if self._resets_approvals_on_push():
            return sorted(a["user"]["username"] for a in approved)
        log.warning("!%s: GitLab doesn't say when approvals were given and the project keeps approvals "
                    "on push, so ferry can't tell an approval of the head from an older one; counting none. "
                    "Enable 'Remove all approvals when commits are added' to fix this.", cr_id)
        return []

    def stale_approvers(self, cr_id: int, sha: str, same_diff: bool = False) -> list[str]:
        """Who approved the MR before `sha` was its head (#87). [] where GitLab doesn't say when approvals were
        given: approving again wouldn't help there. A push that GitLab has no diff version of yet is newer than
        every approval."""
        data = self.client.request("GET", f"{self._p}/merge_requests/{cr_id}/approvals") or {}
        approved = [a for a in data.get("approved_by") or [] if a.get("user")]
        if not approved or not all(a.get("approved_at") for a in approved):
            return []
        return sorted({a["user"]["username"] for a in approved}
                      - set(self._approved_since(cr_id, sha, approved, same_diff)))

    def _approved_since(self, cr_id: int, sha: str, approved: list[dict], same_diff: bool) -> list[str]:
        versions = self._versions(cr_id)
        current = self._newest(v for v in versions if v.get("head_commit_sha") == sha)
        if current is None:
            log.warning("!%s: no diff version for head %s; not counting approvals", cr_id, sha[:8])
            return []
        since = _ts(current["created_at"])
        out = {a["user"]["username"] for a in approved if _ts(a["approved_at"]) >= since}
        if same_diff:
            cache: dict = {}
            for a in approved:
                name = a["user"]["username"]
                if name in out:
                    continue
                at = _ts(a["approved_at"])
                then = self._newest(v for v in versions if _ts(v["created_at"]) <= at)
                if then is not None and self.same_diff_versions(cr_id, then, current, cache):
                    log.info("!%s: %s's approval of %s counts for %s: same diff", cr_id, name,
                             str(then.get("head_commit_sha"))[:8], sha[:8])
                    out.add(name)
        return sorted(out)

    def head_arrived_at(self, cr_id: int, sha: str) -> float | None:
        """When `sha` last became the MR's head, as epoch seconds (GitLab's own diff versions)."""
        t = self._head_arrived(cr_id, sha)
        return t.timestamp() if t else None

    def _head_arrived(self, cr_id: int, sha: str) -> datetime | None:
        """When `sha` last became the MR's head (newest diff version with that head)."""
        v = self._newest(v for v in self._versions(cr_id) if v.get("head_commit_sha") == sha)
        return _ts(v["created_at"]) if v else None

    def _versions(self, cr_id: int) -> list[dict]:
        return [v for v in self.client.paged(f"{self._p}/merge_requests/{cr_id}/versions") if v.get("created_at")]

    @staticmethod
    def _newest(versions) -> dict | None:
        best = None
        for v in versions:
            if best is None or _ts(v["created_at"]) > _ts(best["created_at"]):
                best = v
        return best

    def same_diff_versions(self, cr_id: int, a: dict, b: dict, cache: dict | None = None) -> bool:
        """Whether two MR diff versions change exactly the same thing: GitLab's patch_id_sha (git
        patch-id) agrees AND ferry's own verbatim fingerprint agrees (patch-id ignores whitespace, which
        matters in YAML). Only line numbers in hunk headers may differ. Fails closed: a version not
        fully collected, a diff GitLab didn't send (too large, collapsed, binary, empty), or an error."""
        if a.get("head_commit_sha") == b.get("head_commit_sha"):
            return True
        cache = {} if cache is None else cache
        try:
            fa, fb = (self._fingerprint(cr_id, v, cache) for v in (a, b))
        except Exception as e:  # unreadable: no approval carries over
            log.warning("!%s: couldn't compare diff versions (%s); not keeping approvals", cr_id, type(e).__name__)
            return False
        return fa is not None and fa == fb

    def _fingerprint(self, cr_id: int, version: dict, cache: dict) -> tuple | None:
        vid = version.get("id")
        if vid not in cache:
            cache[vid] = self._compute_fingerprint(cr_id, vid)
        return cache[vid]

    def _compute_fingerprint(self, cr_id: int, vid) -> tuple | None:
        if not isinstance(vid, int):
            return None
        v = self.client.request("GET", f"{self._p}/merge_requests/{cr_id}/versions/{vid}") or {}
        patch_id = v.get("patch_id_sha")
        diffs = v.get("diffs")
        if v.get("state") != "collected" or not patch_id or not isinstance(diffs, list) or not diffs:
            return None
        h = hashlib.sha256()
        for d in sorted(diffs, key=lambda d: (str(d.get("old_path")), str(d.get("new_path")))):
            text = d.get("diff")
            if d.get("too_large") or d.get("collapsed") or not isinstance(text, str) or not text:
                return None
            head = [str(d.get(k)) for k in ("old_path", "new_path", "a_mode", "b_mode",
                                             "new_file", "renamed_file", "deleted_file")]
            h.update(json.dumps([head, _HUNK.sub("@@", text)]).encode())
        return (patch_id, h.hexdigest())

    def rebase(self, cr: ChangeRequest, timeout: float = 90.0, sleep=time.sleep, clock=time.monotonic) -> str:
        """GitLab's own rebase of the MR (PUT .../rebase, the Rebase button): the server rebases the
        source branch as it is on the server, so nothing ferry hasn't seen is ever overwritten, and
        ferry never force-pushes. Returns the new head; raises RebaseFailed (a conflict: GitLab's
        message; or no new head in time), or GitLabError (no permission).

        GitLab clears `rebase_in_progress` before the MR's `sha` catches up with the rebased branch
        (that happens in the push's own refresh), so this waits for the head to move, not for the flag.
        A `merge_error` counts only if it is new: one left from an earlier failure says nothing."""
        mr_path = f"{self._p}/merge_requests/{cr.id}"
        before = (self.client.request("GET", mr_path) or {}).get("merge_error")
        self.client.request("PUT", f"{mr_path}/rebase")
        deadline = clock() + timeout
        while True:
            mr = self.client.request("GET", mr_path, {"include_rebase_in_progress": "true"}) or {}
            new, busy, err = mr.get("sha") or "", mr.get("rebase_in_progress"), mr.get("merge_error")
            if new and new != cr.head_sha and not busy:
                return new
            if not busy and err and err != before:
                raise RebaseFailed(str(err))
            if clock() > deadline:
                raise RebaseFailed(str(err) if not busy and err else
                                   "GitLab's rebase didn't produce a new head in time")
            sleep(1.0)

    def _resets_approvals_on_push(self) -> bool:
        try:
            cfg = self.client.request("GET", f"{self._p}/approvals") or {}
        except GitLabError as e:
            if e.status in (403, 404):
                return False
            raise
        return bool(cfg.get("reset_approvals_on_push"))

    # An upload ferry makes is plain text: GitLab serves it as a file, not rendered.
    REPORT_MAX_BYTES = 5_000_000

    def publish_report(self, cr_id: int, sha: str, name: str, title: str, text) -> str:
        """The full report as a project upload (GitLab has no check runs); returns its link, relative
        to the project (`/uploads/...`), which GitLab resolves in a note."""
        body = text(True).encode()
        if len(body) > self.REPORT_MAX_BYTES:
            body = body[: self.REPORT_MAX_BYTES] + b"\n\n... cut (report size limit)\n"
        slug = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()
        res = self.client.upload(f"{self._p}/uploads", f"{slug}-{sha[:8]}.md", body, "text/markdown")
        return str((res or {}).get("url") or "")

    def list_notes(self, cr_id: int) -> list[Note]:
        notes = self.client.paged(
            f"{self._p}/merge_requests/{cr_id}/notes", {"sort": "asc", "order_by": "created_at"}
        )
        return [
            Note(n["id"], (n.get("author") or {}).get("username") or "", n.get("body", ""), n.get("created_at", ""))
            for n in notes
            if not n.get("system")
        ]

    def post_note(self, cr_id: int, body: str) -> Note:
        n = self.client.request("POST", f"{self._p}/merge_requests/{cr_id}/notes", data={"body": body})
        return Note(n["id"], n["author"]["username"], n.get("body", ""), n.get("created_at", ""))

    def edit_note(self, cr_id: int, note_id: int, body: str) -> Note:
        """Replace the body of a note ferry posted (#89). Raises GitLabError (404 if it was deleted)."""
        n = self.client.request("PUT", f"{self._p}/merge_requests/{int(cr_id)}/notes/{int(note_id)}",
                                data={"body": body})
        return Note(n["id"], n["author"]["username"], n.get("body", ""), n.get("created_at", ""))

    def react(self, cr_id: int, note_id: int, emoji: str = "eyes") -> None:
        """An award emoji on an MR note (#89)."""
        self.client.request("POST", f"{self._p}/merge_requests/{int(cr_id)}/notes/{int(note_id)}/award_emoji",
                            data={"name": emoji})

    def bot_username(self) -> str:
        if self._bot is None:
            self._bot = self.client.request("GET", "/user")["username"]
        return self._bot

    def is_human(self, username: str) -> bool:
        users = self.client.request("GET", "/users", {"username": username}) or []
        if len(users) != 1 or not users[0].get("id"):
            return False
        account = self.client.request("GET", f"/users/{users[0]['id']}")
        return (account.get("username") == username and account.get("bot") is False
                and account.get("user_type", "human") == "human")

    def can_apply(self, username: str) -> bool:
        users = self.client.request("GET", "/users", {"username": username}) or []
        if not users:
            return False
        try:
            member = self.client.request("GET", f"{self._p}/members/all/{users[0]['id']}")
        except GitLabError as e:
            if e.status == 404:
                return False
            raise
        return int(member.get("access_level", 0)) >= 30  # Developer

    def change_requests_for_commit(self, sha: str) -> list[int]:
        mrs = self.client.request("GET", f"{self._p}/repository/commits/{sha}/merge_requests") or []
        return sorted(m["iid"] for m in mrs)
