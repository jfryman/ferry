"""After a push, ferry tells whoever approved an older commit that it doesn't count any more (#87): by name, once
per head, and only where approving again helps. What counts is decided elsewhere. Both backends."""

import json

import pytest
from test_gitlab_service import BOT as GL_BOT
from test_gitlab_service import MR as GL_MR
from test_intake import Change
from test_restart import Killed
from test_service import BOT, NOW_ISO, git

MARK = "ferry:stale-approval"
BEFORE, PUSHED, AFTER, PUSHED_AGAIN = (f"2027-01-15T07:{m}:00Z" for m in ("00", "30", "35", "40"))


class Reviewed(Change):
    """`james`/`pip` on GitHub and `alice`/`bob` on GitLab may apply; `pip` and `bob` opened the change."""

    def __init__(self, kind, repo, tmp_path):
        super().__init__(kind, repo, tmp_path)
        self.reviewer, self.author = ("alice", "bob") if self.gitlab else ("james", "pip")
        self.old = self.w.sha
        self.versions = [(self.old, "2027-01-15T06:00:00Z")]

    def config(self, **apply):
        """Put these `apply` keys into the default branch's ferry.yaml."""
        git(self.repo, "checkout", "-q", "main")
        path = self.repo / "ferry.yaml"
        path.write_text(path.read_text() + "".join(f"  {k}: {json.dumps(v)}\n" for k, v in apply.items()))
        git(self.repo, "commit", "-qam", "config")
        git(self.repo, "push", "-q", str(self.remote), "HEAD:refs/heads/main")
        git(self.repo, "checkout", "-q", "feature")

    def approved(self, user=None, at=BEFORE):
        user = user or self.reviewer
        if self.gitlab:
            self.w.approved_by.append({"user": {"username": user}, "approved_at": at})
        else:
            self.w.reviews.append({"user": {"login": user}, "state": "APPROVED", "commit_id": self.w.sha})

    def send(self, user=None):
        """The event of a push to the head."""
        event = self.event("push", user or self.author)
        return self.svc.handle_request(self.headers(event), event[1])

    def push(self, user=None, at=PUSHED):
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "more")
        self.w.sha = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "push", "-q", "-f", str(self.remote), "HEAD:refs/heads/feature")
        git(self.remote, "update-ref", "refs/merge-requests/1/head" if self.gitlab else "refs/pull/1/head", self.w.sha)
        self.versions.append((self.w.sha, at))
        if self.gitlab:
            self.w.gl.routes[("GET", f"{GL_MR}/versions")] = [
                {"id": i, "head_commit_sha": sha, "created_at": t} for i, (sha, t) in enumerate(self.versions)]
        return self.send(user)

    @property
    def told(self):
        return [b for b in self.bodies() if MARK in b]


@pytest.fixture(params=["github", "gitlab"])
def kind(request):
    return request.param


@pytest.fixture
def side(kind, repo, tmp_path):
    s = Reviewed(kind, repo, tmp_path)
    yield s
    s.svc.stopping.set()
    s.svc.inbox.join()


def test_a_push_after_an_approval_names_the_reviewer_once_per_head(side):
    side.approved()
    assert side.push() == (202, "plan queued")
    [told] = side.told
    assert told.startswith(f"@{side.reviewer}: your approval is for an older commit.")
    assert side.w.sha[:12] in told and side.old[:12] not in told and "approve again" in told
    side.send()  # the same head, once more
    assert len(side.told) == 1
    side.push(at=PUSHED_AGAIN)
    assert len(side.told) == 2 and side.w.sha[:12] in side.told[1]


def test_the_ack_comes_first_and_the_plan_is_as_ever(side):
    side.approved()
    side.push()
    assert "queued" in side.bodies()[0] and MARK in side.bodies()[1]
    assert side.one()["ok"]
    assert "ferry:plan" in side.bodies()[0] and len(side.said) == 2  # the result still takes the ack's place


@pytest.mark.parametrize("when", ["never", "after the push", "dismissed"])
def test_nothing_when_nobody_had_approved(side, when):
    if when == "dismissed":  # GitHub's branch protection; GitLab's "remove all approvals" empties the list
        side.approved()
        if side.gitlab:
            side.w.approved_by.clear()
        else:
            side.w.reviews.append({**side.w.reviews[0], "state": "DISMISSED"})
    side.push()
    if when == "after the push":
        side.approved(at=AFTER)
        side.send()
    assert side.told == []


def test_everyone_with_an_older_approval_is_named_and_nobody_else(side):
    side.svc.vcs.can_apply = lambda user: True
    side.approved()
    side.approved("carol")
    side.push()
    assert f"@{side.reviewer}" in side.told[0] and "@carol" in side.told[0]
    side.approved(at=AFTER)  # on GitHub a second review, on GitLab a new time for the first one
    if side.gitlab:
        side.w.approved_by.pop(0)
    assert side.svc.vcs.stale_approvers(1, side.w.sha) == ["carol"]


@pytest.mark.parametrize("who", ["author", "pusher", "nobody", "ferry"])
def test_only_whoever_can_approve_is_named(side, who):
    """An approval of the author, of someone who pushed, or of someone who may not apply never counts (#25)."""
    side.approved({"author": side.author, "pusher": side.reviewer, "nobody": "mallory",
                   "ferry": GL_BOT if side.gitlab else BOT}[who])
    side.push(user=side.reviewer if who == "pusher" else None)
    assert side.told == []


def test_the_author_is_told_where_their_approval_counts(side):
    side.config(allow_author_approval=True)
    side.approved(side.author)
    side.push()
    assert side.told[0].startswith(f"@{side.author}:")


@pytest.mark.parametrize("why", ["switched off", "plan only", "no approval needed", "closed", "other branch"])
def test_nothing_where_it_would_not_help(side, why):
    side.approved()
    if why == "switched off":
        side.svc.settings.stale_approval_note = False
    elif why == "plan only":
        side.svc.settings.allow_commands = ("plan",)
    elif why == "no approval needed":
        side.config(min_approvals=0)
    elif why == "closed":
        side.w.closed = True
    else:
        setattr(side.w, "target" if side.gitlab else "base", "release")
    side.push()
    assert side.told == []


def test_a_change_that_is_not_planned_automatically_hears_it_too(side):
    side.approved()
    side.svc.settings.disable_autoplan = True
    assert side.push() == (202, "autoplan disabled")
    assert len(side.told) == 1 and side.svc.jobs.empty()


def test_a_rebase_that_keeps_the_approval_is_no_reason(side, monkeypatch):
    if not side.gitlab:
        pytest.skip("GitHub's approvals never outlive a push")
    side.config(keep_approval_on_same_diff=True)
    side.approved()
    monkeypatch.setattr(side.svc.vcs, "same_diff_versions", lambda *a: True)
    side.push()
    assert side.told == []
    monkeypatch.setattr(side.svc.vcs, "same_diff_versions", lambda *a: False)
    side.push(at=PUSHED_AGAIN)
    assert len(side.told) == 1


def test_a_gitlab_that_does_not_say_when_gets_no_comment(side):
    """There ferry counts no approval at all, or GitLab removes them on a push: approving again changes nothing."""
    if not side.gitlab:
        pytest.skip("GitHub says which commit was approved")
    side.w.approved_by.append({"user": {"username": "alice"}})
    side.push()
    assert side.told == []


@pytest.mark.parametrize("arrived", [False, True])
def test_no_second_one_after_a_restart(side, monkeypatch, arrived):
    side.approved()
    real = side.svc.vcs.post_note

    def post(number, body):
        if MARK not in body or arrived:
            real(number, body)
        if MARK in body:
            raise Killed
    with monkeypatch.context() as m:
        m.setattr(side.svc.vcs, "post_note", post)
        with pytest.raises(Killed):
            side.push()
    assert len(side.told) == int(arrived)
    for _ in range(2):
        side.restart()
        assert len(side.told) == 1


def test_a_push_that_was_only_answered_is_told_after_the_restart(side, monkeypatch):
    def die(do):
        raise Killed
    side.approved()
    with monkeypatch.context() as m, pytest.raises(Killed):
        m.setattr(side.svc, "_act", die)
        side.push()
    assert side.said == [] and len(side.svc.state.intake_rows()) == 2
    side.restart()
    assert len(side.told) == 1 and side.svc.jobs.qsize() == 1


@pytest.mark.parametrize("broken", ["stale_approvers", "list_notes", "get_change_request"])
def test_what_cannot_be_read_stops_nothing(side, monkeypatch, broken):
    def down(*a, **kw):
        raise ConnectionError("HTTP 502")
    side.approved()
    monkeypatch.setattr(side.svc.vcs, broken, down)
    assert side.push() == (202, "plan queued")
    assert side.told == [] and side.svc.jobs.qsize() == 1


def test_a_push_costs_one_call_where_nobody_approved(side):
    calls = side.slow(0)[1]
    side.push()
    assert sum("/reviews" in url or "/approvals" in url for _, url in calls) == 1
    assert not any(method == "GET" and ("/comments" in url or "/notes" in url) for method, url in calls)


@pytest.mark.parametrize("api", ["ahead", "behind"])
def test_delayed_push_only_trusts_the_exact_previous_head(side, api):
    if side.gitlab:
        pytest.skip("only GitHub trusted its recorded head when the API disagreed")
    old = side.w.sha
    pushed = "a" * 40
    side.w.sha = pushed
    if api == "behind":
        side.w.sha = old
        side.approved()
        side.w.sha = pushed
    event, body = side.event("push", side.author, at=NOW_ISO)
    side.accept((event, json.dumps({**json.loads(body), "before": old, "after": pushed}).encode()))
    side.w.sha = "b" * 40 if api == "ahead" else old
    if api == "ahead":
        side.approved()
    assert side.reviewer in side.svc.vcs.approvers(1)
    side.restart()
    assert side.reviewer in side.svc.vcs.approvers(1)
    assert len(side.told) == (api == "behind")
    side.restart()
    assert len(side.told) == (api == "behind")
