"""Third-review regressions at 4afe003; no #204 code is needed to check its result contract."""

import pytest

from test_plan_playbook import affected_both, files, repo  # noqa: F401
from test_project_restart import assert_closed, results
from test_restart import Killed, Restartable, kind  # noqa: F401
from test_service import clean_run, git

from ferry.workspace import CheckoutError


def two_inventories(repo):
    """Bind each named playbook to a different inventory, keeping the normal fixture roles."""
    cfg = repo / "ferry.yaml"
    cfg.write_text(
        cfg.read_text()
        .replace("name: site, path: site.yml", "name: site, path: site.yml, inventory: homelab")
        .replace("name: users, path: users.yml", "name: users, path: users.yml, inventory: edge")
        .replace("  - {name: homelab, path: inventories/homelab}",
                 "  - {name: homelab, path: inventories/homelab}\n"
                 "  - {name: edge, path: inventories/edge}")
    )
    directory = repo / "inventories/edge"
    directory.mkdir(parents=True)
    (directory / "hosts.yml").write_text("all: {children: {printers: {hosts: {example: {}}}}}\n")


def make_side(kind, repo, tmp_path):
    side = Restartable(kind, repo, tmp_path, runs=[clean_run() for _ in range(12)])
    affected_both(side)
    return side


@pytest.fixture
def side(kind, repo, tmp_path):  # noqa: F811
    return make_side(kind, repo, tmp_path)


@pytest.mark.parametrize("import_form", ["symlink", "inline-vault"])
def test_unknown_imports_keep_both_inventories(kind, repo, tmp_path, import_form):
    two_inventories(repo)
    cfg = repo / "ferry.yaml"
    cfg.write_text(cfg.read_text().replace("path: users.yml", "path: books/edge.yml"))
    (repo / "site.yml").write_text("- import_playbook: common.yml\n")
    (repo / "common.yml").write_text("- hosts: all\n  gather_facts: false\n  tasks: []\n")
    books = repo / "books"
    books.mkdir()
    if import_form == "symlink":
        (books / "link.yml").symlink_to("../common.yml")
        (books / "edge.yml").write_text("- import_playbook: link.yml\n")
    else:
        # Valid Ansible tagged data, but yaml.safe_load cannot construct !vault.
        (books / "edge.yml").write_text(
            "- import_playbook: ../common.yml\n"
            "- hosts: all\n  gather_facts: false\n  vars: {secret: !vault x}\n  tasks: []\n"
        )
    side = make_side(kind, repo, tmp_path)
    files(side, "common.yml")
    side.say("/ferry plan")
    assert side.one()["ok"]

    observed = {(request.playbook, request.inventory) for request in side.runner.requests}
    assert observed == {
        ("site.yml", "inventories/homelab"),
        ("books/edge.yml", "inventories/edge"),
    }, "an unproven import graph must not exclude common.yml as a foreign playbook file"
    for inventory in ("homelab", "edge"):
        assert side.statuses(f"ferry/apply: {inventory}")[-1][0] != "success"


def kill_second_apply(side, monkeypatch):
    side.planned()
    side.say("/ferry apply")
    run = side.runner.run

    def killed(request):
        result = run(request)
        if not request.check and request.playbook == "users.yml":
            raise Killed
        return result

    with monkeypatch.context() as patch:
        patch.setattr(side.runner, "run", killed)
        with pytest.raises(Killed):
            side.one()
    assert [request.playbook for request in side.runner.requests if not request.check] == [
        "site.yml", "users.yml"]
    assert [marker["playbook"] for _, marker in results(side, "apply", 2)] == ["site"]
    assert side.rows == ["ok", "running"]


def test_moved_head_closes_interrupted_named_apply(side, monkeypatch):
    kill_second_apply(side, monkeypatch)
    before, requests, statuses = side.bodies(), list(side.runner.requests), list(side.posted)
    old = side.w.sha
    # Push a real successor to the fake host's remote, without running a new job.
    git(side.repo, "commit", "--allow-empty", "-qm", "next head")
    current = git(side.repo, "rev-parse", "HEAD")
    git(side.repo, "push", "-q", str(side.remote), "HEAD:refs/heads/feature")
    git(side.remote, "update-ref",
        "refs/merge-requests/1/head" if side.gitlab else "refs/pull/1/head", current)
    side.w.sha = current
    assert current != old and side.svc.vcs.get_change_request(1).head_sha == current
    with pytest.raises(CheckoutError, match="moved on"):
        side.svc.workspace.pull_request(1, old)

    side.restart()

    assert side.runner.requests == requests  # recovery must never rerun Ansible
    assert side.rows == ["ok", "error"], "a moved head must not leave the old apply running forever"
    recovery = "\n".join(body for body in side.bodies() if body not in before)
    assert "homelab/users" in recovery and "may have stopped part-way" in recovery
    assert not side.svc.state.unfinished_jobs() and not side.svc._unread
    assert all(status["state"] != "success" for status in side.posted[len(statuses):])
    assert side.statuses("ferry/apply: homelab")[-1][0] != "success"
    after = side.bodies()
    side.restart()
    assert side.bodies() == after and side.rows == ["ok", "error"]
    assert side.runner.requests == requests


def test_transient_checkout_keeps_named_apply_retryable(side, monkeypatch):
    kill_second_apply(side, monkeypatch)
    before, requests, statuses = side.bodies(), list(side.runner.requests), list(side.posted)
    old = side.w.sha
    checkout = side.svc.workspace.pull_request
    attempts = []

    def transient(number, sha):
        attempts.append((number, sha))
        if len(attempts) == 1:
            raise CheckoutError("temporary fetch failure")
        return checkout(number, sha)

    with monkeypatch.context() as patch:
        patch.setattr(side.svc.workspace, "pull_request", transient)
        side.restart()
        assert side.svc.vcs.get_change_request(1).head_sha == old
        assert side.rows == ["ok", "running"] and side.svc._unread == {2}
        assert side.bodies() == before and side.posted == statuses
        assert side.runner.requests == requests
        side.svc.recover_acks(only={2})

    assert len(attempts) >= 2 and all(attempt == (1, old) for attempt in attempts)
    assert side.rows == ["ok", "error"] and not side.svc._unread
    assert_closed(side, "users")
    recovery = "\n".join(body for body in side.bodies() if body not in before)
    assert "homelab/users" in recovery and "may have stopped part-way" in recovery
    assert side.runner.requests == requests


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_named_inventory_results_have_reasons(kind, repo, tmp_path, action):
    two_inventories(repo)
    side = make_side(kind, repo, tmp_path)
    if action == "apply":
        side.planned()
    side.say(f"/ferry {action}")
    result = side.one()
    assert result["ok"]
    assert set(result["inventories"]) == {"homelab", "edge"}
    assert {(request.playbook, request.inventory) for request in side.runner.requests
            if request.check == (action == "plan")} == {
        ("site.yml", "inventories/homelab"), ("users.yml", "inventories/edge")}
    assert {inventory: outcome["playbooks"].keys()
            for inventory, outcome in result["inventories"].items()} == {
        "homelab": {"site"}, "edge": {"users"}}
    # The forthcoming job-page consumer reads o["reasons"] for each inventory.
    # Check the producer contract directly; do not import or merge #204.
    missing = [inventory for inventory, outcome in result["inventories"].items()
               if not isinstance(outcome.get("reasons"), list)]
    assert missing == [], f"{action} inventory results need reasons lists: {missing}"
