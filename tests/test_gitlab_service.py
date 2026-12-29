"""ferry serve for GitLab end to end: real git remote with refs/merge-requests/N/head, real Workspace
and SQLiteLocks, a fake GitLab API and canned ansible runs. Webhooks carry X-Gitlab-Token as GitLab
sends it."""

import base64
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
from fakes import FakeRunner
from test_gitlab import API, FakeGitLab
from test_service import (SCOPE_CASES, clean_run, git, scope_commit, scope_fixture,
                          scope_push_base)

from ferry.gitlab_service import GitLabService, verify_token
from ferry.locks import SQLiteLocks, new_lock
from ferry.service import Job, Settings, make_handler
from ferry.vcs.gitlab import GitLabBackend, GitLabClient
from ferry.workspace import Workspace, _git_env

SECRET = b"glsecret"
BOT = "project_9_bot"
NOW = 1_800_000_000.0
NOW_GL = "2027-01-15 08:00:00 UTC"  # NOW, as GitLab writes timestamps in hooks
P = "/projects/acme%2Fansible"
MR = f"{P}/merge_requests/1"
PUSHED = "2026-11-20T12:00:00.000Z"  # when the MR's current head arrived


class World:
    def __init__(self, repo, tmp_path, runs=()):
        tmp_path.mkdir(parents=True, exist_ok=True)
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "t@t")
        git(repo, "config", "user.name", "t")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "main")
        git(repo, "checkout", "-qb", "feature")
        hv = repo / "inventories/homelab/host_vars/ntp-1.yml"
        hv.parent.mkdir(parents=True, exist_ok=True)
        hv.write_text("chrony_servers: [10.0.0.4]\n")
        (repo / "ferry.yaml").write_text((repo / "ferry.yaml").read_text() + "  min_approvals: 0\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "mr")
        self.sha = git(repo, "rev-parse", "HEAD")
        bare = tmp_path / "remote.git"
        git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
        git(bare, "update-ref", "refs/merge-requests/1/head", self.sha)

        self.gl = FakeGitLab()
        self.notes, self.approved_by = [], []
        self.merge_status = "mergeable"
        self.developers = {"alice", "bob"}
        g = self.gl
        g.routes[("GET", MR)] = lambda u, d: (200, self.mr_json())
        g.routes[("GET", f"{MR}/diffs")] = [{"old_path": "inventories/homelab/host_vars/ntp-1.yml",
                                             "new_path": "inventories/homelab/host_vars/ntp-1.yml"},
                                            {"old_path": "ferry.yaml", "new_path": "ferry.yaml"}]
        g.routes[("GET", f"{MR}/notes")] = lambda u, d: (200, self.notes)
        g.routes[("POST", f"{MR}/notes")] = self._post
        g.routes[("GET", f"{MR}/approvals")] = lambda u, d: (200, {"approved_by": self.approved_by})
        g.routes[("GET", f"{MR}/versions")] = [{"head_commit_sha": self.sha, "created_at": PUSHED},
                                               {"head_commit_sha": "0" * 40, "created_at": "2026-11-20T09:00:00Z"}]
        g.routes[("GET", "/user")] = {"username": BOT}
        ids = {"alice": 1, "bob": 2, "mallory": 3}
        g.routes[("GET", "/users")] = lambda u, d: (200, [{"id": i} for n, i in ids.items() if f"username={n}" in u])
        for name, i in ids.items():
            g.routes[("GET", f"{P}/members/all/{i}")] = (
                lambda u, d, name=name: (200, {"access_level": 30 if name in self.developers else 20}))
        self.runner = FakeRunner(*runs)
        self.envs = []
        self.locks = SQLiteLocks(tmp_path / "state" / "locks.db")
        self.svc = GitLabService(
            settings=Settings(repo="acme/ansible", project_id="9", ssh_user="root"),
            vcs=GitLabBackend(GitLabClient(API, "tok", transport=g), "acme/ansible", pipeline_blocks=True),
            locks=self.locks,
            workspace=Workspace(tmp_path / "work", f"file://{bare}", change_ref="refs/merge-requests/{number}/head",
                                git_user="oauth2"),
            secret=SECRET,
            runner_factory=self._runner,
            clock=lambda: NOW,
        )

    def mr_json(self):
        return {"iid": 1, "sha": self.sha, "source_branch": "feature", "target_branch": self.target,
                "author": {"username": self.author}, "state": "closed" if self.closed else "opened", "draft": False,
                "detailed_merge_status": self.merge_status, "diverged_commits_count": self.behind, "web_url": "https://gitlab.example.com/acme/ansible/-/merge_requests/1"}

    author = "bob"
    target = "main"  # MR 1's target branch, as the API says
    behind = 0  # diverged_commits_count
    closed = False  # what the API says about MR 1

    def _runner(self, checkout, marker, env):
        self.envs.append((checkout, env))
        return self.runner

    def _post(self, url, d):
        self._note_ids = getattr(self, "_note_ids", 0) + 1  # ids are never reused
        n = {"id": self._note_ids, "author": {"username": BOT}, "body": d["body"], "created_at": "t"}
        self.notes.append(n)
        self.gl.routes[("PUT", f"{MR}/notes/{n['id']}")] = lambda u, d, n=n: self._edit(n, d)
        return 201, n

    def _edit(self, n, d):
        if n not in self.notes:  # deleted
            return 404, {"message": "404 Not found"}
        n["body"] = d["body"]
        return 200, n

    def deliver(self, event, payload, delivery=None, token=SECRET.decode()):
        self._n = getattr(self, "_n", 0) + 1
        body = json.dumps({**payload, "_seq": self._n}).encode()  # distinct bodies, like real deliveries
        return self.svc.handle(event, delivery or f"uuid-{self._n}", token, body)

    def mr_event(self, action="open", draft=False, fork=False, oldrev=None, changes=None, project=None, user="bob",
                 at=NOW_GL):
        attrs = {"iid": 1, "action": action, "draft": draft, "source_project_id": 7 if fork else 9,
                 "target_branch": self.target,
                 "target_project_id": 9, "last_commit": {"id": self.sha}, "author_id": 2, "updated_at": at}
        if oldrev:
            attrs["oldrev"] = oldrev
        return {"object_kind": "merge_request", "user": {"username": user},
                "project": project or {"id": 9, "path_with_namespace": "acme/ansible"},
                "object_attributes": attrs, "changes": changes or {}}

    def note_event(self, note, user="alice", noteable="MergeRequest", at=NOW_GL, updated=None, head=None, nid=None):
        self._nid = getattr(self, "_nid", 5000) + 1  # every note is a new note unless nid says
        self.awards = getattr(self, "awards", [])
        self.gl.routes[("POST", f"{MR}/notes/{self._nid if nid is None else nid}/award_emoji")] = (
            lambda u, d, i=(self._nid if nid is None else nid): (self.awards.append((i, d["name"])), (201, d))[1])
        return {"object_kind": "note", "user": {"username": user},
                "project": {"id": 9, "path_with_namespace": "acme/ansible"},
                "object_attributes": {"id": self._nid if nid is None else nid,
                                      "note": note, "noteable_type": noteable, "action": "create",
                                      "created_at": at, "updated_at": updated or at},
                "merge_request": {"iid": 1, "state": "opened", "last_commit": {"id": head or self.sha}}}

    def drain(self):
        out = []
        while not self.svc.jobs.empty():
            out.append(self.svc.run_job(self.svc.jobs.get()))
        return out


@pytest.fixture
def world(repo, tmp_path):
    return World(repo, tmp_path / "world", runs=(clean_run(), clean_run()))


# ---- webhook decisions ---------------------------------------------------------------------------


def test_token_check():
    assert verify_token(SECRET, "glsecret")
    assert not verify_token(SECRET, "glsecreT") and not verify_token(SECRET, None) and not verify_token(SECRET, "")
    assert not verify_token(SECRET, "glsecreté")  # non-ASCII doesn't raise
    assert not verify_token(b"", "")


def test_bad_token_duplicate_and_foreign_deliveries(world):
    ev = world.mr_event()
    assert world.deliver("Merge Request Hook", ev, "u1", token="wrong") == (401, "bad token")
    assert world.deliver("Merge Request Hook", ev, "u1", token=None)[0] == 401
    assert world.deliver("Merge Request Hook", ev, "u1")[1] == "plan queued"
    assert world.deliver("Merge Request Hook", ev, "u1")[1] == "duplicate delivery"
    other = world.mr_event(project={"id": 10, "path_with_namespace": "acme/other"})
    assert world.deliver("Merge Request Hook", other)[1] == "not this service's project"
    by_id = world.mr_event(project={"id": 9, "path_with_namespace": "acme/renamed"})
    assert world.deliver("Merge Request Hook", by_id)[1] == "plan already queued or running"  # the project id still matches
    assert world.deliver("Push Hook", {"project": {"id": 9}})[1] == "ignored event Push Hook"
    assert world.svc.jobs.qsize() == 1


def test_which_mr_events_plan(world):
    assert world.deliver("Merge Request Hook", world.mr_event("reopen"))[1] == "plan queued"
    assert world.deliver("Merge Request Hook", world.mr_event("update", oldrev="a" * 40))[1] == "plan already queued or running"
    ready = {"draft": {"previous": True, "current": False}}
    assert world.deliver("Merge Request Hook", world.mr_event("update", changes=ready))[1] == "plan already queued or running"
    retitled = {"title": {"previous": "a", "current": "b"}}
    assert world.deliver("Merge Request Hook", world.mr_event("update", changes=retitled))[1] == \
        "ignored merge_request.update"
    assert world.deliver("Merge Request Hook", world.mr_event("approved"))[1] == "ignored merge_request.approved"
    job = world.svc.jobs.get()
    assert (job.action, job.pr, job.sha, job.user) == ("plan", 1, world.sha, "bob")


@pytest.mark.parametrize("kw,why", [({"draft": True}, "draft"), ({"fork": True}, "fork")])
def test_drafts_and_forks_are_not_planned(world, kw, why):
    assert why in world.deliver("Merge Request Hook", world.mr_event(**kw))[1]
    assert world.svc.jobs.empty()


def test_plan_rule_waits_for_a_developer(world):
    world.author = "mallory"
    assert world.deliver("Merge Request Hook", world.mr_event())[1] == "waiting for /ferry plan"
    assert world.deliver("Merge Request Hook", world.mr_event("update", oldrev="a" * 40))[1] == "waiting for /ferry plan"
    assert len(world.notes) == 1  # said once per head
    assert "Developer access" in world.notes[0]["body"] and "MR's playbooks" in world.notes[0]["body"]
    assert world.svc.jobs.empty()
    assert world.deliver("Note Hook", world.note_event("/ferry plan", user="mallory"))[1] == \
        "plan refused: no Developer access"
    assert "needs Developer access" in world.notes[-1]["body"]
    assert world.deliver("Note Hook", world.note_event("/ferry plan", user="alice"))[1] == "plan queued"
    job = world.svc.jobs.get()
    assert (job.action, job.pr, job.sha, job.user) == ("plan", 1, world.sha, "alice")


def test_push_by_a_non_developer_waits(world):
    # bob (a Developer) authored the MR; mallory pushed into it: her code, so the plan rule is hers.
    assert world.deliver("Merge Request Hook", world.mr_event("update", oldrev="a" * 40, user="mallory"))[1] == \
        "waiting for /ferry plan"
    assert world.svc.jobs.empty() and "pushes from users" in world.notes[-1]["body"]
    assert world.deliver("Merge Request Hook", world.mr_event("update", oldrev="a" * 40, user="alice"))[1] == \
        "plan queued"


def test_apply_from_a_non_developer_is_refused_before_any_job(world):
    calls = []
    world.svc.runner_factory = lambda *a: calls.append(a)
    assert world.deliver("Note Hook", world.note_event("/ferry apply", user="mallory"))[1] == \
        "apply refused: no Developer access"
    assert world.svc.jobs.empty() and not calls  # no checkout, no credentials, no runner
    assert "needs Developer access" in world.notes[-1]["body"]


def test_queue_is_bounded(world):
    world.svc.settings.max_queued_jobs = 2
    world.svc.__post_init__()
    assert world.deliver("Note Hook", world.note_event("/ferry apply"))[0] == 202
    assert world.deliver("Note Hook", world.note_event("/ferry apply"))[0] == 202
    assert world.deliver("Note Hook", world.note_event("/ferry apply")) == (503, "queue full, try again later")
    assert world.deliver("Merge Request Hook", world.mr_event("close"))[0] == 503
    assert world.svc.jobs.qsize() == 2


def test_note_parsing(world):
    assert world.deliver("Note Hook", world.note_event("/plan"))[1] == "not a ferry command"
    assert world.deliver("Note Hook", world.note_event("lgtm"))[1] == "not a ferry command"
    assert world.deliver("Note Hook", world.note_event("/ferry apply", user=BOT))[1] == "own comment"
    assert world.deliver("Note Hook", world.note_event("/ferry apply", noteable="Issue"))[1] == "not a new MR comment"
    edited = world.note_event("/ferry apply")
    edited["object_attributes"]["action"] = "update"
    assert world.deliver("Note Hook", edited)[1] == "not a new MR comment"
    assert world.deliver("Note Hook", world.note_event("/ferry apply homelab"))[1] == "apply queued"
    assert world.svc.jobs.get().inventory == "homelab"


# ---- jobs end to end -----------------------------------------------------------------------------


def apply_reasons(world, delivery):
    world.deliver("Note Hook", world.note_event("/ferry apply"), delivery=delivery)
    [result] = world.drain()
    return result, result.get("inventories", {}).get("homelab", {}).get("reasons", [])


def test_plan_then_apply_then_close(world):
    world.deliver("Merge Request Hook", world.mr_event())
    [plan] = world.drain()
    assert plan["ok"], plan
    assert "ferry:plan" in world.notes[-1]["body"] and "comment `/ferry apply`" in world.notes[-1]["body"]
    assert world.locks.get("homelab").holder == 1
    checkout, env = world.envs[-1]
    assert env["ANSIBLE_REMOTE_USER"] == "root" and not checkout.exists()

    # The MR set min_approvals: 0 in its own ferry.yaml; the default branch's still needs one.
    result, reasons = apply_reasons(world, "a1")
    assert not result["ok"] and any("approval" in r for r in reasons)

    # An approval given before the current head was pushed is for an older commit.
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T11:59:59Z"}]
    result, reasons = apply_reasons(world, "a2")
    assert not result["ok"] and any("has 0" in r for r in reasons)

    # GitLab hasn't worked out mergeability yet, or the MR's pipeline is still running: refuse.
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    for status, n in (("checking", "a3"), ("ci_still_running", "a4")):
        world.merge_status = status
        result, reasons = apply_reasons(world, n)
        assert not result["ok"] and f"MR is not mergeable ({status})" in reasons
    world.merge_status = "mergeable"

    result, reasons = apply_reasons(world, "a5")
    assert result["ok"], result
    assert world.runner.requests[-1].check is False
    assert "ferry apply" in world.notes[-1]["body"]

    world.closed = True
    world.deliver("Merge Request Hook", world.mr_event("merge"))
    [unlock] = world.drain()
    assert unlock["released"] == ["homelab"] and world.locks.get("homelab") is None


def test_close_releases_locks(world):
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    assert world.locks.get("homelab").holder == 1
    world.closed = True
    assert world.deliver("Merge Request Hook", world.mr_event("close"))[1] == "unlock queued"
    [unlock] = world.drain()
    assert unlock["released"] == ["homelab"]


def test_mr_that_moved_on_is_skipped_quietly(world):
    world.svc.jobs.put(Job("plan", 1, "0" * 40, "bob"))
    [result] = world.drain()
    assert "moved on" in result["error"] and not world.notes and not world.runner.requests


def test_gitlab_git_auth_header():
    env = _git_env("glpat-x", "oauth2")
    assert env["GIT_CONFIG_VALUE_0"] == "Authorization: Basic " + base64.b64encode(b"oauth2:glpat-x").decode()


# ---- HTTP ----------------------------------------------------------------------------------------


def test_http_endpoints(world):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(world.svc))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    body = json.dumps(world.mr_event()).encode()

    def post(token, key):
        return urllib.request.Request(f"{base}/webhook", data=body, method="POST", headers={
            "X-Gitlab-Event": "Merge Request Hook", "X-Gitlab-Token": token, "Idempotency-Key": key,
            "X-Gitlab-Event-UUID": "same-for-both", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(post("glsecret", "k1")) as resp:
            assert resp.status == 202 and b"received" in resp.read()
        with world.svc.jobs.not_empty:
            assert world.svc.jobs.not_empty.wait_for(lambda: bool(world.svc.jobs.queue), 3)
        with urllib.request.urlopen(post("glsecret", "k1")) as resp:  # GitLab's retry: same key
            assert b"duplicate delivery" in resp.read()
        with urllib.request.urlopen(f"{base}/healthz") as resp:
            assert json.loads(resp.read())["queued"] == 1
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(post("nope", "k2"))
        assert e.value.code == 401
    finally:
        httpd.shutdown()


# ---- ferry serve wiring --------------------------------------------------------------------------


def test_build_gitlab_service_from_env(tmp_path, monkeypatch):
    from ferry import cli

    fake = FakeGitLab()
    fake.routes[("GET", "/projects/acme%2Fansible")] = {
        "id": 9, "path_with_namespace": "acme/ansible", "default_branch": "trunk",
        "http_url_to_repo": "https://gitlab.example.com/acme/ansible.git"}
    fake.routes[("GET", "/user")] = {"username": BOT}
    monkeypatch.setattr(cli, "GitLabClient", lambda api, token: GitLabClient(api, token, transport=fake))
    (tmp_path / "token").write_text("tok\n")
    (tmp_path / "secret").write_text("glsecret\n")
    for k in [k for k in __import__("os").environ if k.startswith(("FERRY_", "GITHUB_"))]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("FERRY_GITLAB_URL", "https://gitlab.example/")
    with pytest.raises(SystemExit, match="FERRY_GITLAB_PROJECT.*FERRY_LOCK_DB.*SECRET.*TOKEN"):
        cli.build_service()
    monkeypatch.setenv("FERRY_GITLAB_PROJECT", "acme/ansible")
    monkeypatch.setenv("FERRY_GITLAB_TOKEN_FILE", str(tmp_path / "token"))
    monkeypatch.setenv("FERRY_WEBHOOK_SECRET_FILE", str(tmp_path / "secret"))
    monkeypatch.setenv("FERRY_LOCK_DB", str(tmp_path / "locks.db"))
    monkeypatch.setenv("FERRY_WORKDIR", str(tmp_path / "work"))
    svc = cli.build_service()  # FERRY_VCS unset: FERRY_GITLAB_URL picks GitLab
    assert isinstance(svc, GitLabService) and svc.secret == SECRET
    assert (svc.settings.repo, svc.settings.project_id, svc.settings.default_branch) == ("acme/ansible", "9", "trunk")
    assert svc.workspace.remote == "https://gitlab.example.com/acme/ansible.git"
    assert svc.workspace.git_user == "oauth2" and svc.workspace._tok() == "tok"
    assert svc.vcs.pipeline_blocks and fake.calls[0][1] == f"{API}/projects/acme%2Fansible"


def test_serve_startup_retries_while_the_code_host_is_unreachable(monkeypatch):
    import urllib.error

    from ferry import cli
    from ferry.vcs.gitlab import GitLabError

    calls, waits = [], []

    def flaky(vcs=None):
        calls.append(vcs)
        if len(calls) < 3:
            raise urllib.error.URLError("Temporary failure in name resolution")
        return "svc"

    monkeypatch.setattr(cli, "build_service", flaky)
    assert cli.build_service_with_retry(attempts=5, sleep=waits.append) == "svc"
    assert len(calls) == 3 and waits == [1.0, 2.0]

    def unauthorized(vcs=None):  # a wrong token is not transient: fail at once
        calls.append(vcs)
        raise GitLabError(401, "GET", "/user", "unauthorized")

    calls.clear()
    monkeypatch.setattr(cli, "build_service", unauthorized)
    with pytest.raises(GitLabError):
        cli.build_service_with_retry(attempts=5, sleep=waits.append)
    assert len(calls) == 1


# ---- replays (#11) -------------------------------------------------------------------------------


def test_a_replayed_body_is_a_duplicate_under_any_uuid(world, tmp_path):
    from ferry.state import SQLiteState
    world.svc.state = SQLiteState(tmp_path / "state.db")
    body = json.dumps(world.note_event("/ferry plan")).encode()
    assert world.svc.handle("Note Hook", "u1", SECRET.decode(), body)[1] == "plan queued"
    assert world.svc.handle("Note Hook", "u2", SECRET.decode(), body)[1] == "duplicate delivery"
    world.svc.state = SQLiteState(tmp_path / "state.db")  # after a restart too
    assert world.svc.handle("Note Hook", "u3", SECRET.decode(), body)[1] == "duplicate delivery"
    assert world.svc.jobs.qsize() == 1


@pytest.mark.parametrize("kw,why", [
    ({"at": "2027-01-15 07:49:00 UTC"}, "stale event"),
    ({"updated": "2027-01-15T07:40:00.000Z"}, "stale event"),
    ({"at": "2027-01-15 08:10:00 UTC"}, "in the future"),
    ({"at": None}, "no readable timestamp"),
])
def test_old_notes_are_refused(world, kw, why):
    assert why in world.deliver("Note Hook", world.note_event("/ferry apply", **kw))[1]
    assert world.svc.jobs.empty()


def test_a_replayed_mr_close_releases_nothing(world):
    assert "stale" in world.deliver("Merge Request Hook", world.mr_event("close", at="2027-01-14 08:00:00 UTC"))[1]
    assert world.svc.jobs.empty()
    assert world.deliver("Merge Request Hook", world.mr_event("close"))[1] == "unlock queued"


# ---- comments pin the head (#12) and refused applies cost no credentials (#13) -------------------


def test_a_note_runs_the_head_it_was_written_against(world):
    # The hook says the MR head was another commit: the author pushed after the note.
    assert world.deliver("Note Hook", world.note_event("/ferry plan", head="b" * 40))[1] == \
        "plan refused: the head isn't the one commented on"
    assert "moved from `bbbbbbbbbbbb`" in world.notes[-1]["body"] and world.svc.jobs.empty()
    assert world.deliver("Note Hook", world.note_event("/ferry plan"))[1] == "plan queued"
    job = world.svc.jobs.get()
    assert (job.sha, job.pinned) == (world.sha, True)


def test_a_head_that_arrived_after_the_note_is_refused(world):
    world.gl.routes[("GET", f"{MR}/versions")] = [{"head_commit_sha": world.sha, "created_at": "2027-01-15T08:00:30.000Z"}]
    assert world.deliver("Note Hook", world.note_event("/ferry plan"))[1].startswith("plan refused")
    assert "arrived after the comment" in world.notes[-1]["body"]
    assert f"--sha {world.sha[:12]}" in world.notes[-1]["body"]
    # Naming the commit is explicit: it runs that commit, if it's still the head.
    assert world.deliver("Note Hook", world.note_event(f"/ferry plan --sha {world.sha[:12]}"))[1] == "plan queued"
    assert world.deliver("Note Hook", world.note_event("/ferry plan --sha 1234567"))[1].startswith("plan refused")
    assert "names `1234567`" in world.notes[-1]["body"]


def test_unreadable_diff_versions_refuse(world):
    world.gl.routes[("GET", f"{MR}/versions")] = lambda u, d: (500, {"message": "boom"})
    assert world.deliver("Note Hook", world.note_event("/ferry apply"))[1].startswith("apply refused")
    assert "hasn't seen when" in world.notes[-1]["body"]


def test_a_pinned_job_whose_mr_moved_is_reported_and_runs_nothing(world):
    assert world.deliver("Note Hook", world.note_event("/ferry plan"))[1] == "plan queued"
    world.sha = "c" * 40  # a push lands while the job waits in the queue
    [result] = world.drain()
    assert "moved from" in result["error"] and not world.runner.requests
    assert "ferry plan: not run" in world.notes[-1]["body"]


def test_a_refused_apply_mints_no_credentials(world, monkeypatch):
    import contextlib
    from ferry import service as service_mod
    minted = []

    @contextlib.contextmanager
    def creds(bao, ssh_user):
        minted.append(1)
        yield {"ANSIBLE_REMOTE_USER": "root"}
    monkeypatch.setattr(service_mod, "job_credentials", creds)
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    assert len(minted) == 1  # the plan
    result, reasons = apply_reasons(world, "x1")
    assert not result["ok"] and any("approval" in r for r in reasons)
    assert len(minted) == 1 and "ferry apply" in world.notes[-1]["body"]  # refused on the MR, no credentials
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    result, _ = apply_reasons(world, "x2")
    assert result["ok"] and len(minted) == 2


# ---- unlock without git (#14) --------------------------------------------------------------------


def test_close_releases_locks_without_reaching_git(world):
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    world.locks.try_acquire(new_lock("retired", 1, world.sha, "pip"))  # an inventory no longer in ferry.yaml
    world.svc.workspace.remote = "file:///nonexistent/gone.git"  # git is unreachable
    world.closed = True
    world.deliver("Merge Request Hook", world.mr_event("close"))
    [unlock] = world.drain()
    assert unlock["ok"] and unlock["released"] == ["homelab", "retired"]
    assert world.locks.get("homelab") is None


def test_a_reopened_mr_keeps_its_locks(world):
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    world.deliver("Merge Request Hook", world.mr_event("close"))  # but it's open again by the time the job runs
    [unlock] = world.drain()
    assert unlock["released"] == [] and "open again" in unlock["skipped"]
    assert world.locks.get("homelab").holder == 1


# ---- metrics and job history (#16) ---------------------------------------------------------------


def test_metrics_count_gitlab_rejects_and_jobs(world, monkeypatch):
    refused = threading.Event()
    count = world.svc.count_reject

    def counted(status, text):
        count(status, text)
        if "no Developer access" in text:
            refused.set()

    monkeypatch.setattr(world.svc, "count_reject", counted)
    import socket
    from ferry.service import BoundedHTTPServer
    httpd = BoundedHTTPServer(("127.0.0.1", 0), make_handler(world.svc))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def post(token, payload, key):
        body = json.dumps(payload).encode()
        req = urllib.request.Request(f"{base}/webhook", data=body, method="POST", headers={
            "X-Gitlab-Event": "Note Hook", "X-Gitlab-Token": token, "Idempotency-Key": key})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code
    try:
        assert post("nope", world.note_event("/ferry plan"), "k1") == 401
        ev = world.note_event("/ferry plan")
        assert "received" in post(SECRET.decode(), ev, "k2")
        assert "duplicate" in post(SECRET.decode(), ev, "k3")
        assert "stale" in post(SECRET.decode(), world.note_event("/ferry plan", at="2027-01-15 07:00:00 UTC"), "k4")
        assert "no Developer access" in post(SECRET.decode(), world.note_event("/ferry plan", user="mallory"), "k5")
        assert refused.wait(3)
        with world.svc.jobs.not_empty:
            assert world.svc.jobs.not_empty.wait_for(lambda: bool(world.svc.jobs.queue), 3)
        with world.svc._enqueue_mutex:  # queue notification precedes the end of intake
            pass
        with urllib.request.urlopen(f"{base}/jobs") as resp:
            [active] = json.loads(resp.read())["active"]
        assert (active["action"], active["state"]) == ("plan", "queued")
        world.drain()
        with urllib.request.urlopen(f"{base}/metrics") as resp:
            text = resp.read().decode()
        for reason in ("bad_auth", "duplicate", "stale", "no_access"):
            assert f'ferry_webhook_rejected_total{{reason="{reason}"}} 1' in text, reason
        assert 'ferry_jobs_total{action="plan",result="ok"} 1' in text
        for leak in ("alice", "mallory", world.sha[:7], SECRET.decode(), "acme"):
            assert leak not in text, leak
        with urllib.request.urlopen(f"{base}/jobs") as resp:
            [job] = json.loads(resp.read())["jobs"]
        assert (job["action"], job["pr"], job["user"], job["result"]) == ("plan", 1, "alice", "ok")
        assert not {"error", "reasons"} & set(job)
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---- #21: closed MRs get no plan, no credentials, no lock -----------------------------------------

@pytest.mark.parametrize("command", ["/ferry plan", "/ferry apply"])
def test_commands_on_a_closed_mr_are_refused_at_the_webhook(world, monkeypatch, command):
    from test_service import count_credentials
    minted = count_credentials(monkeypatch)
    world.closed = True
    status, text = world.deliver("Note Hook", world.note_event(command))
    assert status == 202 and "closed" in text
    assert world.svc.jobs.empty() and not minted
    assert "is closed" in world.notes[-1]["body"]
    assert world.locks.get("homelab") is None


def test_a_plan_queued_before_the_mr_closed_runs_nothing(world, monkeypatch):
    from test_service import count_credentials
    minted = count_credentials(monkeypatch)
    assert world.deliver("Note Hook", world.note_event("/ferry plan"))[0] == 202
    world.closed = True
    [result] = world.drain()
    assert result["result"] == "skipped" and not minted and not world.runner.requests
    assert world.locks.get("homelab") is None


# ---- #22: target branch -----------------------------------------------------------------------------

def test_an_mr_into_another_branch_is_not_planned(world, monkeypatch):
    from test_service import count_credentials
    minted = count_credentials(monkeypatch)
    world.target = "feature-x"
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    assert not minted and not world.runner.requests and world.locks.get("homelab") is None


@pytest.mark.parametrize("command", ["/ferry plan", "/ferry apply"])
def test_commands_on_an_mr_into_another_branch_are_refused(world, monkeypatch, command):
    from test_service import count_credentials
    minted = count_credentials(monkeypatch)
    world.target = "feature-x"
    world.deliver("Note Hook", world.note_event(command))
    world.drain()
    assert not minted and not world.runner.requests
    assert "`feature-x`" in world.notes[-1]["body"]


def test_an_mr_retargeted_after_its_plan_is_not_applied(world, monkeypatch):
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    minted = count_credentials_gl(monkeypatch)
    world.target = "feature-x"
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    world.deliver("Note Hook", world.note_event("/ferry apply"))
    [result] = world.drain()
    assert not result["ok"] and not minted and len(world.runner.requests) == 1


def count_credentials_gl(monkeypatch):
    from test_service import count_credentials
    return count_credentials(monkeypatch)


# ---- #23: up to date with the target ----------------------------------------------------------------

def test_an_mr_behind_main_is_planned_with_a_warning_and_its_apply_refused(world, monkeypatch):
    from test_service import count_credentials
    world.behind = 1
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    assert "1 commit(s) behind `main`" in world.notes[-1]["body"]
    minted = count_credentials(monkeypatch)
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    result, reasons = apply_reasons(world, "b1")
    assert not result["ok"] and not minted and any("rebase or merge `main`" in r for r in reasons)
    world.behind = 0
    result, _ = apply_reasons(world, "b2")
    assert result["ok"] and len(minted) == 1


def test_main_moving_after_the_plan_refuses_the_mr_apply(world, monkeypatch):
    from test_service import count_credentials
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    world.behind = 3
    minted = count_credentials(monkeypatch)
    result, reasons = apply_reasons(world, "b3")
    assert not result["ok"] and not minted and any("3 commit(s) behind" in r for r in reasons)


# ---- #37: a note triggers at most one job --------------------------------------------------------

def test_a_note_replayed_with_a_fresh_idempotency_key_and_new_bytes_is_refused(world):
    ev = world.note_event("/ferry plan", nid=777)
    first = json.dumps(ev).encode()
    assert world.svc.handle("Note Hook", "key-1", SECRET.decode(), first) == (202, "plan queued")
    again = json.dumps(ev, indent=2, sort_keys=True).encode()
    assert world.svc.handle("Note Hook", "key-2", SECRET.decode(), again) == (200, "duplicate comment")
    assert world.svc.jobs.qsize() == 1


def test_the_same_note_id_in_another_project_is_not_a_duplicate(world):
    # Key is per project: GitLab note ids are global today, but the key doesn't rely on it.
    a = world.svc._comment_key("note", 9, 777)
    b = world.svc._comment_key("note", 10, 777)
    assert a != b


@pytest.mark.parametrize("nid", [None, "", "7", 0, False])
def test_a_note_command_without_a_usable_id_is_refused(world, nid):
    ev = world.note_event("/ferry plan")
    if nid is None:
        del ev["object_attributes"]["id"]
    else:
        ev["object_attributes"]["id"] = nid
    status, text = world.deliver("Note Hook", ev)
    assert status == 400 and "note id" in text and world.svc.jobs.empty()


def test_a_replayed_apply_note_after_a_refusal_posts_nothing_new(world):
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    ev = world.note_event("/ferry apply", nid=31337)
    world.svc.handle("Note Hook", "k1", SECRET.decode(), json.dumps(ev).encode())
    world.drain()
    n = len(world.notes)
    assert world.svc.handle("Note Hook", "k2", SECRET.decode(),
                            json.dumps(ev, separators=(",", ":")).encode())[1] == "duplicate comment"
    assert world.svc.jobs.empty() and len(world.notes) == n


def test_a_note_that_failed_mid_check_can_be_redelivered(world):
    from ferry.vcs.gitlab import GitLabError
    ev = world.note_event("/ferry plan", nid=4040)
    body = json.dumps(ev).encode()
    route = world.gl.routes[("GET", MR)]
    world.gl.routes[("GET", MR)] = lambda u, d: (502, {"message": "bad gateway"})
    with pytest.raises(GitLabError):
        world.svc.handle("Note Hook", "r-1", SECRET.decode(), body)
    world.gl.routes[("GET", MR)] = route
    assert world.svc.handle("Note Hook", "r-2", SECRET.decode(), json.dumps(ev, indent=1).encode()) == \
        (202, "plan queued")


# ---- #24 on GitLab: signed, anchored markers --------------------------------------------------------

def test_an_unsigned_marker_from_the_bot_account_does_not_make_a_plan(world):
    import json as _json
    from ferry import render
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    fake = {"v": 1, "inventory": "homelab", "sha": world.sha, "limit": "ntp-1", "everything": False,
            "noop": False, "clean": True, "at": NOW, "config": "x"}
    world.notes.append({"id": 99, "author": {"username": BOT}, "created_at": "t",
                        "body": "### ferry plan\n\n" + render.marker("plan", fake)})
    result, reasons = apply_reasons(world, "forged-1")
    assert not result["ok"] and any("no ferry plan" in r for r in reasons)
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    assert render.trusted_marker(world.notes[-1]["body"], world.svc.marker_key()) is not None


# ---- #25 on GitLab: approvals from people who pushed to the MR --------------------------------------

APPROVED_AFTER_HEAD = "2026-11-20T12:05:00Z"


def test_a_developer_who_pushed_then_approved_does_not_count(world, monkeypatch):
    from test_service import count_credentials
    world.deliver("Merge Request Hook", world.mr_event())  # bob's MR
    world.drain()
    world.deliver("Merge Request Hook", world.mr_event("update", oldrev="1" * 40, user="alice"))  # alice pushes
    world.drain()
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": APPROVED_AFTER_HEAD}]
    minted = count_credentials(monkeypatch)
    result, reasons = apply_reasons(world, "c1")
    assert not result["ok"] and not minted
    assert any("`alice` pushed or authored" in r for r in reasons), reasons


def test_a_pusher_from_gitlabs_push_events_does_not_count(world):
    world.gl.routes[("GET", f"{P}/events")] = [
        {"action_name": "pushed to", "author": {"username": "alice"}, "push_data": {"ref": "feature", "ref_type": "branch"}}]
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": APPROVED_AFTER_HEAD}]
    result, reasons = apply_reasons(world, "c2")
    assert not result["ok"] and any("`alice`" in r for r in reasons)


def test_an_unreadable_push_event_list_refuses(world):
    world.gl.routes[("GET", f"{P}/events")] = lambda u, d: (500, {"message": "x"})
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": APPROVED_AFTER_HEAD}]
    result, reasons = apply_reasons(world, "c3")
    assert not result["ok"] and any("couldn't tell who pushed" in r for r in reasons)


def test_an_approval_from_someone_who_never_pushed_still_applies(world):
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": APPROVED_AFTER_HEAD}]
    result, _ = apply_reasons(world, "c4")
    assert result["ok"]


def test_gitlab_service_installs_collections_in_the_executor(world, monkeypatch, tmp_path):
    from ferry import executor as executor_mod
    world.svc.settings.executor_socket = "/run/ferry/executor.sock"
    asked = []
    monkeypatch.setattr(executor_mod, "install_collections", lambda sock, co, **kw: asked.append(co) or "/x")
    co = tmp_path / "co"
    co.mkdir()
    (co / "requirements.yml").write_text("collections: [a.b]\n")
    assert world.svc._collections(co)["ANSIBLE_COLLECTIONS_PATH"].startswith("/x") and asked == [co]
    world.svc.settings.galaxy = "skip"
    assert world.svc._collections(co) == {} and len(asked) == 1


# ---- #27 on GitLab ----------------------------------------------------------------------------------

def test_require_inventory_on_gitlab(repo, tmp_path, monkeypatch):
    from test_service import count_credentials
    (repo / "inventories/prod").mkdir(parents=True, exist_ok=True)
    (repo / "inventories/prod/hosts.yml").write_text("all: {hosts: {ntp-1: {}}}\n")
    (repo / "ferry.yaml").write_text(
        "inventories:\n  - {name: homelab, path: inventories/homelab}\n  - {name: prod, path: inventories/prod}\n"
        "policy:\n  check_mode_false_allow: ['roles/printer_guard/**']\n"
        "apply:\n  require_inventory: true\n")
    w = World(repo, tmp_path / "w", runs=(clean_run(), clean_run(), clean_run()))
    w.deliver("Note Hook", w.note_event("/ferry plan"))
    w.drain()
    w.approved_by = [{"user": {"username": "alice"}, "approved_at": APPROVED_AFTER_HEAD}]
    minted = count_credentials(monkeypatch)
    result, _ = apply_reasons(w, "inv-1")
    assert not result["ok"] and not minted and "`homelab`, `prod`" in w.notes[-1]["body"]
    w.deliver("Note Hook", w.note_event("/ferry apply homelab"), delivery="inv-2")
    [ok] = w.drain()
    assert ok["ok"], ok


# ---- #28 on GitLab ----------------------------------------------------------------------------------

def test_gitlab_freeze_and_autoplan_switches(world, tmp_path, monkeypatch):
    from test_service import count_credentials
    world.svc.settings.switch_dir = str(tmp_path)
    (tmp_path / "disable-autoplan").touch()
    assert "autoplan" in world.deliver("Merge Request Hook", world.mr_event())[1]
    (tmp_path / "disable-apply").touch()
    minted = count_credentials(monkeypatch)
    status, text = world.deliver("Note Hook", world.note_event("/ferry apply"))
    assert "disabled" in text and world.svc.jobs.empty() and not minted
    assert "applies are disabled" in world.notes[-1]["body"]
    assert world.deliver("Note Hook", world.note_event("/ferry plan"))[1] == "plan queued"


# ---- #29 on GitLab ----------------------------------------------------------------------------------

def test_gitlab_statuses_and_no_self_deadlock(world):
    posted = []
    world.gl.routes[("POST", f"{P}/statuses/{world.sha}")] = lambda u, d: (posted.append(d) or 201, d)
    world.svc.settings.commit_status = True
    world.svc.vcs.own_status_prefix = "ferry/"
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    assert [p["state"] for p in posted if p["name"] == "ferry/plan: homelab"] == ["running", "success"]
    assert [p["state"] for p in posted if p["name"] == "ferry/apply: homelab"] == ["pending"]
    # "Pipelines must succeed": ferry's own pending status is all that's not green.
    world.merge_status = "ci_still_running"
    world.gl.routes[("GET", f"{P}/repository/commits/{world.sha}/statuses")] = [
        {"name": "ferry/apply: homelab", "status": "pending", "author": {"username": BOT}},
        {"name": "lint", "status": "success"}]
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": APPROVED_AFTER_HEAD}]
    result, reasons = apply_reasons(world, "st-1")
    assert result["ok"], reasons
    assert [p["state"] for p in posted if p["name"] == "ferry/apply: homelab"][-1] == "success"


def gitlab_statuses(world):
    """GitLab's state machine for external statuses: what it refuses, ferry's status keeps."""
    held, posted = {}, []

    def handler(u, d):
        now, new = held.get(d["name"]), d["state"]
        if now in ("pending", "running") and (new == now or (now, new) == ("running", "pending")):
            return 400, {"message": f"Cannot transition status via :enqueue from :{now}"}
        held[d["name"]] = new
        posted.append(d)
        return 201, d
    world.gl.routes[("POST", f"{P}/statuses/{world.sha}")] = handler
    world.svc.settings.commit_status = True
    return held, posted


def test_gitlab_a_refused_apply_never_stays_running(world):
    """#117: GitLab refuses running -> pending, so "not applied" used to leave the status running."""
    held, posted = gitlab_statuses(world)
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    assert held["ferry/apply: homelab"] == "pending"
    result, reasons = apply_reasons(world, "refused-1")  # no approval
    assert not result["ok"] and reasons
    assert held["ferry/apply: homelab"] == "failed"
    assert posted[-1]["description"] == f"refused: {reasons[0]}"[:140]
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": APPROVED_AFTER_HEAD}]
    result, reasons = apply_reasons(world, "applied-1")  # a later apply still turns it green
    assert result["ok"], reasons
    assert held["ferry/apply: homelab"] == "success"


# ---- /ferry unlock, /ferry help, notes that don't parse (#30) ------------------------------------


def test_unlock_by_a_developer_releases_the_lock_and_the_old_plan_no_longer_applies(world):
    world.deliver("Merge Request Hook", world.mr_event())
    [plan] = world.drain()
    assert plan["ok"] and world.locks.get("homelab").holder == 1
    assert world.deliver("Note Hook", world.note_event("/ferry unlock"))[1] == "unlock queued"
    [unlock] = world.drain()
    assert unlock["ok"] and unlock["released"] == ["homelab"] and world.locks.get("homelab") is None
    assert "@alice released the lock on `homelab`" in world.notes[-1]["body"]
    assert world.locks.try_acquire(new_lock("homelab", 2, "b" * 40, "bob")) is None  # another MR can plan
    world.locks.release("homelab", 2)
    [entry] = [j for j in world.svc.state.jobs() if j["action"] == "unlock"]
    assert (entry["pr"], entry["user"], entry["result"]) == (1, "alice", "ok")
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    result, reasons = apply_reasons(world, "after-unlock")
    assert not result["ok"] and reasons == [
        "the lock was released with `/ferry unlock` by `alice` after the latest plan: re-run the plan"]


def test_unlock_by_a_non_developer_is_refused_and_the_lock_stays(world):
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    assert world.deliver("Note Hook", world.note_event("/ferry unlock", user="eve"))[1] == \
        "unlock refused: no Developer access"
    assert world.svc.jobs.empty() and world.locks.get("homelab").holder == 1
    assert "`/ferry unlock` needs Developer access" in world.notes[-1]["body"]


def test_unlock_on_an_mr_without_the_lock_changes_nothing(world):
    world.locks.try_acquire(new_lock("homelab", 7, "c" * 40, "bob"))
    world.deliver("Note Hook", world.note_event("/ferry unlock"))
    [unlock] = world.drain()
    assert unlock["result"] == "refused" and world.locks.get("homelab").holder == 7
    assert "doesn't hold any inventory lock" in world.notes[-1]["body"]


def test_help_and_bad_notes_get_one_rate_limited_reply(world):
    assert world.deliver("Note Hook", world.note_event("/ferry aply"))[1] == "not understood: help posted"
    assert "`/ferry help`" in world.notes[-1]["body"]
    n = len(world.notes)
    assert world.deliver("Note Hook", world.note_event("/ferry help"))[1] == "help already posted recently"
    for body in ("lgtm", "try /ferry aply", "/ferryboat"):
        assert world.deliver("Note Hook", world.note_event(body))[1] == "not a ferry command"
    assert len(world.notes) == n and world.svc.jobs.empty()


# ---- #89: ack straight away, then edit that note into the result -----------------------------------

ACK = "\u23f3 **ferry"


def test_a_note_command_is_acked_and_the_ack_becomes_the_result(world):
    ev = world.note_event("/ferry plan")
    assert world.deliver("Note Hook", ev)[1] == "plan queued"
    [ack] = world.notes
    assert ack["body"].startswith(ACK) and "queued (job 1)" in ack["body"] and "ferry:" not in ack["body"]
    assert world.awards == [(ev["object_attributes"]["id"], "eyes")]
    [plan] = world.drain()
    assert plan["ok"]
    [result] = world.notes
    assert result["id"] == ack["id"] and result["body"].rstrip().splitlines()[-1].startswith("<!-- ferry:plan ")
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    world.deliver("Note Hook", world.note_event("/ferry apply", user="alice"))
    [applied] = world.drain()
    assert applied["ok"], applied
    assert len(world.notes) == 2 and "ferry:apply" in world.notes[-1]["body"]


def test_an_automatic_plan_is_acked_on_gitlab(world):
    world.deliver("Merge Request Hook", world.mr_event())
    assert world.notes[0]["body"].startswith(ACK)
    world.drain()
    assert len(world.notes) == 1 and "ferry:plan" in world.notes[0]["body"]


def test_a_refusal_edits_the_ack_on_gitlab(world):
    world.deliver("Merge Request Hook", world.mr_event())
    world.drain()
    world.deliver("Note Hook", world.note_event("/ferry apply"))  # not approved
    [refused] = world.drain()
    assert refused["result"] == "refused"
    assert len(world.notes) == 2 and "refused" in world.notes[-1]["body"]


def test_an_ack_that_cannot_be_edited_falls_back_on_gitlab(world):
    world.deliver("Note Hook", world.note_event("/ferry plan"))
    world.notes.clear()  # someone deleted the ack
    [plan] = world.drain()
    assert plan["ok"]
    [result] = world.notes
    assert result["id"] == 2 and "ferry:plan" in result["body"]
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    world.deliver("Note Hook", world.note_event("/ferry apply", user="alice"))
    [applied] = world.drain()
    assert applied["ok"], applied


def test_a_failed_award_never_stops_the_job_on_gitlab(world):
    ev = world.note_event("/ferry plan")
    world.gl.routes[("POST", f"{MR}/notes/{ev['object_attributes']['id']}/award_emoji")] = lambda u, d: (403, {})
    assert world.deliver("Note Hook", ev)[1] == "plan queued"
    [plan] = world.drain()
    assert plan["ok"]


# ---- #102: /ferry plan --limit -------------------------------------------------------------------

def test_plan_limit_end_to_end(repo, tmp_path):
    from fakes import resolve_run
    world = World(repo, tmp_path / "world", runs=(resolve_run(["ntp-1"], ["ntp-1", "printer-2"]), clean_run(),
                                                  clean_run()))
    assert world.deliver("Note Hook", world.note_event("/ferry plan --limit 'all:!printer-2'"))[1] == "plan queued"
    [plan] = world.drain()
    assert plan["ok"], plan
    body = world.notes[-1]["body"]
    assert "limited to `all:!printer-2`" in body and "excluded by the limit" in body and "printer-2" in body
    assert world.runner.requests[1].limit == "ntp-1"
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    world.deliver("Note Hook", world.note_event("/ferry apply", user="bob"))
    [applied] = world.drain()
    assert applied["ok"], applied
    assert world.runner.requests[2].limit == "ntp-1" and not world.runner.requests[2].check


def test_apply_with_a_limit_is_refused_at_the_webhook(world):
    status, text = world.deliver("Note Hook", world.note_event("/ferry apply --limit x"))
    assert (status, text) == (202, "apply refused: bad --limit") and world.svc.jobs.empty()
    assert "takes no `--limit`" in world.notes[-1]["body"]


def test_a_bad_limit_is_refused_at_the_webhook(world):
    status, text = world.deliver("Note Hook", world.note_event("/ferry plan --limit '{{x}}'"))
    assert text == "plan refused: bad --limit" and world.svc.jobs.empty()
    assert "no templates" in world.notes[-1]["body"]


@pytest.mark.parametrize("text", ["/ferry plan --tags=dns,,web", "/ferry plan --skip-tags 'a b'", "/ferry apply --tags=dns", "/ferry apply --skip-tags=telemetry"])
def test_task_selection_refusals(world, text):
    world.deliver("Note Hook", world.note_event(text))
    assert world.svc.jobs.empty() and not world.runner.requests
    assert "takes no" in world.notes[-1]["body"] or "didn't run" in world.notes[-1]["body"] or "didn't understand" in world.notes[-1]["body"]


def test_tagged_plan_apply_and_audit(world):
    world.deliver("Note Hook", world.note_event("/ferry plan --tags dns --skip-tags=telemetry"))
    assert world.drain()[0]["ok"]
    world.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    world.deliver("Note Hook", world.note_event("/ferry apply", user="bob"))
    assert world.drain()[0]["ok"]
    assert all((r.tags, r.skip_tags) == ("dns", "telemetry") for r in world.runner.requests)
    assert "Partial task selection" in world.notes[-1]["body"]
    assert all(row["tags"] == "dns" and row["skip_tags"] == "telemetry" for row in world.svc.state.jobs(2))


def test_whole_plan_covers_named_request_until_done(world, monkeypatch):
    world.deliver("Merge Request Hook", world.mr_event())
    ack = world.notes[0]["id"]

    def again():
        return world.deliver("Note Hook", world.note_event("/ferry plan homelab"))

    assert again() == (202, "plan already queued or running")
    assert "#note_" + str(ack) in world.notes[-1]["body"]
    run = world.svc._plan_or_apply

    def during(job):
        assert again() == (202, "plan already queued or running")
        return run(job)

    monkeypatch.setattr(world.svc, "_plan_or_apply", during)
    [result] = world.drain()
    assert result["ok"] and len(world.runner.requests) == 1
    assert again() == (202, "plan queued")


def test_manual_plan_coverage_respects_options_and_order(world):
    def request(cmd):
        return world.deliver("Note Hook", world.note_event("/ferry " + cmd))[1]

    assert request("plan homelab") == "plan queued"
    assert request("plan homelab") == "plan already queued or running"
    assert request("plan") == "plan queued"
    assert request("plan --limit foo") == "plan queued"
    assert request("plan --tags dns") == "plan queued"
    assert request("plan --tags dns --skip-tags telemetry") == "plan queued"
    assert request("plan --tags dns --skip-tags telemetry") == "plan already queued or running"
    assert request("unlock") == "unlock queued"
    assert request("plan") == "plan queued"

@pytest.mark.parametrize("stall", ["lookup", "ack", "status", "access", "denied", "author"])
def test_gitlab_http_access_deadline_and_early_answer(world, monkeypatch, stall):
    from concurrent.futures import ThreadPoolExecutor

    svc = world.svc
    svc.settings.commit_status = True
    svc._inventories = ("homelab",)
    entered, release = threading.Event(), threading.Event()
    name = {"lookup": "get_change_request", "status": "set_status", "ack": "post_note",
            "access": "can_apply", "denied": "post_note", "author": "plan_identity"}[stall]
    original = getattr(svc.vcs, name)

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(svc.vcs, name, blocked)
    monkeypatch.setattr(svc, "access_timeout", 0.2, raising=False)
    user = "mallory" if stall == "denied" else "alice"
    event = "Merge Request Hook" if stall == "author" else "Note Hook"
    body = json.dumps(world.mr_event() if stall == "author" else world.note_event("/ferry plan", user=user)).encode()
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc)) as server, ThreadPoolExecutor(2) as pool:
        server.daemon_threads = False
        pool.submit(server.handle_request)
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/webhook", data=body,
                                     headers={"X-Gitlab-Event": event, "X-Gitlab-Token": SECRET.decode()})

        def send():
            with urllib.request.urlopen(req, timeout=6) as response:
                return response.status, response.read()

        future = pool.submit(send)
        try:
            assert entered.wait(2)
            status, answer = future.result(timeout=2)
            assert status == 202
            if stall in ("access", "author"):
                assert b"timed out" in answer
            elif stall == "denied":
                assert b"no Developer access" in answer
        finally:
            release.set()
    assert svc.jobs.qsize() == (0 if stall in ("access", "denied", "author") else 1)
    if stall in ("access", "denied", "author"):
        assert world.notes and not world.runner.requests


def test_gitlab_policy_refusal_preserves_locks_and_skips_credentials(repo, tmp_path, monkeypatch):
    from test_catchup import _three_inventories
    from ferry.engine import Engine

    _three_inventories(repo)
    w = World(repo, tmp_path)
    w.locks.try_acquire(new_lock("homelab", 7, "c" * 40, "alice"))
    w.gl.routes[("GET", f"{P}/merge_requests/7")] = dict(w.mr_json(), iid=7, sha="c" * 40)
    w.locks.try_acquire(new_lock("edge", 99, "d" * 40, "gone"))  # missing MR
    assert w.locks.get("lab") is None
    minted = count_credentials_gl(monkeypatch)
    held, posted = gitlab_statuses(w)
    with monkeypatch.context() as policy:
        policy.setattr(Engine, "policy_check", lambda self: ["static policy violation"])
        w.deliver("Merge Request Hook", w.mr_event())
        [plan] = w.drain()
    assert not plan["ok"] and not minted
    assert set(plan["inventories"]) == {"homelab", "edge", "lab"}
    for inv, result in plan["inventories"].items():
        assert not result["ok"] and result["reasons"][0] == "policy check failed:"
        assert any("policy check failed" in n["body"] and f"`{inv}`" in n["body"] for n in w.notes)
        assert held[f"ferry/plan: {inv}"] == "failed"
        assert any(s["name"] == f"ferry/plan: {inv}" and s["description"] == "plan refused" for s in posted)
    assert w.locks.get("homelab").holder == 7
    assert w.locks.get("edge").holder == 99
    assert w.locks.get("lab") is None

    git(tmp_path / "remote.git", "update-ref", "refs/merge-requests/2/head", w.sha)
    mr2 = f"{P}/merge_requests/2"
    routes = w.gl.routes
    routes[("GET", mr2)] = dict(w.mr_json(), iid=2)
    routes[("GET", f"{mr2}/diffs")] = routes[("GET", f"{MR}/diffs")]
    routes[("GET", f"{mr2}/notes")] = []
    routes[("POST", f"{mr2}/notes")] = w._post
    later = w.svc.run_job(Job("plan", 2, w.sha, "bob", inventory="lab"))
    assert later["ok"], later
    assert minted and w.locks.get("lab").holder == 2
    assert w.locks.get("homelab").holder == 7
    assert w.locks.get("edge").holder == 99


def test_gitlab_plan_conflict_leaves_earlier_inventory_free(repo, tmp_path):
    from ferry.locks import new_lock

    cfg = repo / "ferry.yaml"
    cfg.write_text(cfg.read_text().replace(
        "  - {name: homelab, path: inventories/homelab}",
        "  - {name: homelab, path: inventories/homelab}\n"
        "  - {name: second, path: inventories/homelab}"))
    w = World(repo, tmp_path / "two-inventory")
    other = new_lock("second", "run:other", "other-sha", "operator")
    assert w.locks.try_acquire(other) is None
    w.deliver("Merge Request Hook", w.mr_event())
    w.drain()
    assert any("locked by an operator run" in n["body"] for n in w.notes)
    assert not w.runner.requests
    assert w.locks.get("second") == other
    assert w.locks.try_acquire(new_lock("homelab", 2, "new-sha", "other")) is None


def test_gitlab_scope_renders_unreadable_playbook_reason(repo, tmp_path):
    role_file = "roles/unused/tasks/main.yml"
    (repo / "site.yml").write_text("- import_playbook: playbooks/not-present.yml\n")
    w = World(repo, tmp_path / "broken-import", runs=(clean_run(),))
    w.gl.routes[("GET", f"{MR}/diffs")] = [{"old_path": role_file, "new_path": role_file}]
    w.deliver("Merge Request Hook", w.mr_event())
    w.drain()
    assert w.runner.requests and w.runner.requests[0].limit is None
    assert any("could not inspect head role usage in playbooks/not-present.yml" in n["body"]
               for n in w.notes)


def gitlab_scope_world(repo, tmp_path, case, runs):
    scope_fixture(repo, case)
    path = tmp_path / "world"
    w = World(repo, path, runs=runs)
    bare = path / "remote.git"
    w.sha, paths = scope_commit(repo, bare, "refs/merge-requests/1/head", case)
    w.gl.routes[("GET", f"{MR}/diffs")] = [{"old_path": f, "new_path": f} for f in paths]
    w.gl.routes[("GET", f"{MR}/versions")] = [{"head_commit_sha": w.sha, "created_at": PUSHED}]
    w.approved_by = [{"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"}]
    return w, bare


def gitlab_scope_plan(w):
    assert w.deliver("Note Hook", w.note_event("/ferry plan"))[1] == "plan queued"
    [plan] = w.drain()
    assert plan["ok"], plan


def gitlab_scope_apply(w):
    assert w.deliver("Note Hook", w.note_event("/ferry apply homelab"))[1] == "apply queued"
    [out] = w.drain()
    return out


@pytest.mark.parametrize("case,limit", SCOPE_CASES)
def test_scope_plan_then_apply(repo, tmp_path, case, limit):
    w, _ = gitlab_scope_world(repo, tmp_path, case, (clean_run(), clean_run()))
    gitlab_scope_plan(w)
    out = gitlab_scope_apply(w)
    assert out["ok"], out
    assert [(r.check, r.limit) for r in w.runner.requests] == [(True, limit), (False, limit)]


def test_apply_rejects_changed_scope_until_replanned(repo, tmp_path):
    w, bare = gitlab_scope_world(repo, tmp_path, "control", (clean_run(), clean_run(), clean_run()))
    gitlab_scope_plan(w)
    scope_push_base(repo, bare)
    out = gitlab_scope_apply(w)
    assert not out["ok"]
    assert "scope differs from the plan's: re-run the plan" in out["inventories"]["homelab"]["reasons"]
    gitlab_scope_plan(w)
    out = gitlab_scope_apply(w)
    assert out["ok"], out
    assert [(r.check, r.limit) for r in w.runner.requests] == [
        (True, "printers"), (True, "lab:printers"), (False, "lab:printers"),
    ]
