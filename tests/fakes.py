"""Test doubles: an in-memory VCS backend and a runner that returns canned ansible events."""

from __future__ import annotations

import json

from ferry.results import RunResult, parse_events
from ferry.runner import RunRequest
from ferry.vcs.base import ChangeRequest, Note, NotFound


class FakeVCS:
    def __init__(self, bot="ferry-bot"):
        self.bot = bot
        self.crs: dict[int, ChangeRequest] = {}
        self.files: dict[int, list[str]] = {}
        self.approvals: dict[int, list[str]] = {}
        self.notes: dict[int, list[Note]] = {}
        self.developers = {"james", "pip"}
        self.commit_mrs: dict[str, list[int]] = {}
        self.rule_blockers: dict[int, list[str]] = {}
        self.lookup_errors: dict[int, Exception] = {}  # get_change_request(id) raises this
        self.behind: dict[int, int | Exception] = {}  # commits the base has that the PR doesn't
        self.contributors_of: dict[int, set | Exception] = {}  # who authored/committed/pushed
        self._next = 1

    def add_cr(self, cr_id, sha="a" * 40, author="pip", files=None, **kw):
        self.crs[cr_id] = ChangeRequest(cr_id, sha, f"b{cr_id}", kw.pop("target", "main"), author,
                                        kw.pop("state", "opened"), **kw)
        self.files[cr_id] = files or []
        self.approvals.setdefault(cr_id, [])
        self.notes.setdefault(cr_id, [])
        return self.crs[cr_id]

    def get_change_request(self, cr_id):
        if cr_id in self.lookup_errors:
            raise self.lookup_errors[cr_id]
        if cr_id not in self.crs:
            raise NotFound(f"no change request {cr_id}")
        return self.crs[cr_id]

    def merge_rule_blockers(self, cr):
        return list(self.rule_blockers.get(cr.id, []))

    def behind_by(self, cr):
        v = self.behind.get(cr.id, 0)
        if isinstance(v, Exception):
            raise v
        return v

    def contributors(self, cr):
        v = self.contributors_of.get(cr.id, {cr.author})
        if isinstance(v, Exception):
            raise v
        return set(v)

    def changed_files(self, cr_id):
        return list(self.files[cr_id])

    def approvers(self, cr_id):
        return list(self.approvals[cr_id])

    def list_notes(self, cr_id):
        return list(self.notes[cr_id])

    def post_note(self, cr_id, body, author=None):
        n = Note(self._next, author or self.bot, body)
        self._next += 1
        self.notes[cr_id].append(n)
        return n

    def edit_note(self, cr_id, note_id, body):
        for i, n in enumerate(self.notes[cr_id]):
            if n.id == note_id:
                self.notes[cr_id][i] = Note(n.id, n.author, body, n.created_at)
                return self.notes[cr_id][i]
        raise NotFound(f"no note {note_id}")

    def react(self, cr_id, note_id, emoji="eyes"):
        self.reactions = getattr(self, "reactions", []) + [(cr_id, note_id, emoji)]

    def bot_username(self):
        return self.bot

    def can_apply(self, username):
        return username in self.developers

    def change_requests_for_commit(self, sha):
        return self.commit_mrs.get(sha, [])


def ev_result(host, task, status, role=None, diff=None, msg=None, no_log=False):
    return json.dumps({
        "type": "result", "host": host, "task": task, "role": role, "status": status,
        "changed": status == "changed", "diff": diff or [], "msg": msg, "no_log": no_log, "action": "x",
        "play": "p",
    })


def ev_stats(**hosts):
    return json.dumps({"type": "stats", "hosts": hosts})


def stats(ok=1, changed=0, failures=0, unreachable=0, skipped=0):
    return {"ok": ok, "changed": changed, "failures": failures, "unreachable": unreachable, "skipped": skipped}


class FakeRunner:
    """Returns the next canned event list; records every request."""

    def __init__(self, *runs, busy_marker="FERRY_HOST_BUSY"):
        self.queue = list(runs)
        self.requests: list[RunRequest] = []
        self.busy_marker = busy_marker

    def run(self, req: RunRequest) -> RunResult:
        self.requests.append(req)
        lines, rc, *tail = self.queue.pop(0) if self.queue else ([ev_stats()], 0)
        return parse_events(lines, self.busy_marker, rc=rc, log_tail=tail[0] if tail else "")


def resolve_run(limit_hosts, scope_hosts, rc=0):
    """What ferry's resolve_limit.yml reports (#102): the hosts the pattern and the scope match."""
    return ([ev_result("localhost", "ferry_resolve_limit", "ok",
                       msg={"limit": list(limit_hosts), "scope": list(scope_hosts)}),
             ev_stats(localhost=stats())], rc)


class CommitStatuses:
    """The commit statuses of one commit, as the code host keeps them. GitHub takes every one. GitLab has a state
    machine: a status that is pending or running can't go to pending again, nor from running to running, and what
    it refuses changes neither state, text nor link. Its answer is the real one (#212)."""

    def __init__(self, gitlab, author, taken=None):
        self.gitlab, self.author, self.held = gitlab, author, {}
        self.taken = [] if taken is None else taken  # the posts that counted, in order
        self.refused = []
        self.down = {}  # method -> the HTTP status it fails with

    def post(self, sha, data):
        if self.down.get("POST"):
            return self.down["POST"], {"message": "down"}
        name, new = data["name" if self.gitlab else "context"], data["state"]
        now = self.held.get(name, {}).get("state")
        event = {"pending": "enqueue", "running": "run"}.get(new)
        if self.gitlab and event and (now == "running" or now == new):
            self.refused.append(data)
            return 400, {"message": f"Cannot transition status via :{event} from :{now} "
                                    f"(Reason(s): Status cannot transition via \"{event}\")"}
        self.taken.append(data)
        self.held[name] = {"sha": sha, "state": new, "description": data["description"],
                           "target_url": data.get("target_url"), "author": self.author}
        return 201, data

    def get(self, sha):
        if self.down.get("GET"):
            return self.down["GET"], {"message": "down"}
        if self.gitlab:
            return 200, [{"sha": sha, "name": n, "status": s["state"], "description": s["description"],
                          "target_url": s["target_url"], "author": {"username": s["author"]}}
                         for n, s in self.held.items()]
        return 200, {"sha": sha, "statuses": [{"context": n, **{k: s[k] for k in ("state", "description", "target_url")}}
                                              for n, s in self.held.items()]}

    def route(self, routes, project, sha):
        """Answer for `sha` below `project` (a path). To read them, a shortened commit does."""
        routes[("POST", f"{project}/statuses/{sha}")] = lambda q, d: self.post(sha, d)
        for ref in (sha, sha[:12]):
            routes[("GET", f"{project}/repository/commits/{ref}/statuses" if self.gitlab else
                    f"{project}/commits/{ref}/status")] = lambda q, d: self.get(sha)

    def says(self, name):
        s = self.held[name]
        return s["state"], s["description"]
