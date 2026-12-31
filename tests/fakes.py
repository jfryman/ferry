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


def ev_play(*hosts, tags=("all",), skip_tags=()):
    return json.dumps({"type": "play", "play": "p", "hosts": list(hosts), "hosts_total": len(hosts),
                       "tags": list(tags), "skip_tags": list(skip_tags)})


def covered(run):
    """A canned run with the play event real Ansible writes first: it targets every host of the final stats."""
    lines, *rest = run
    hosts = [host for line in lines if json.loads(line)["type"] == "stats" for host in json.loads(line)["hosts"]]
    return ([ev_play(*hosts), *lines], *rest)


def resolve_run(limit_hosts, scope_hosts, rc=0):
    """What ferry's resolve_limit.yml reports (#102): the hosts the pattern and the scope match."""
    return ([ev_result("localhost", "ferry_resolve_limit", "ok",
                       msg={"limit": list(limit_hosts), "scope": list(scope_hosts)}),
             ev_stats(localhost=stats())], rc)
