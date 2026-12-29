"""#203: a plan with a selection (`--tags`, `--skip-tags`, `--limit`) that reaches no host or runs no
task doesn't make `ferry/apply` succeed: it says nothing about the rest of the change. An inventory
where the change itself has no host stays "nothing to apply", whatever the selection.

Real ansible-playbook on local connections, through the service, on both code hosts."""

from copy import deepcopy
import json
from shutil import copytree, ignore_patterns
import sys

import pytest
import yaml
from fakes import FakeRunner, FakeVCS, ev_result, ev_stats, stats
from test_gitlab_service import MR as GL_MR
from test_gitlab_service import P as GL_P
from test_service import R
from test_shared_plans import Side, kind  # noqa: F401 - the fixture

from ferry import cli, config, render
from ferry.engine import Engine, Outcome, matched_no_hosts, matched_nothing, nothing_to_apply
from ferry.locks import MemoryLocks
from ferry.runner import AnsibleRunner
from ferry.sanitize import Redactor

SHA = "c0ffee" + "0" * 34
ROLE = "roles/klipper_extras/tasks/main.yml"
LEFT = "plan the whole change to see that nothing is left"
NOTHING = ("success", "nothing to apply")


def tree(repo, facts=False, hosts="printers", two=False):
    """One play with one task, tagged `dns`; inventory `homelab` has a host for it, `fleet` (two=True,
    and first) only one that no play targets."""
    (repo / "site.yml").write_text(
        f"- name: Dns\n  hosts: {hosts}\n  gather_facts: {str(facts).lower()}\n  gather_subset: ['!all', '!min']\n"
        "  tasks:\n    - ansible.builtin.include_role: {name: klipper_extras}\n      tags: [dns]\n")
    (repo / ROLE).write_text("- {name: Write dns, ansible.builtin.debug: {msg: hi}, changed_when: true, tags: [dns]}\n")
    (repo / "roles/klipper_extras/meta/main.yml").unlink()
    local = f"vars: {{ansible_connection: local, ansible_python_interpreter: {sys.executable}}}"
    (repo / "inventories/homelab/hosts.yml").write_text(
        f"all: {{{local}, children: {{printers: {{hosts: {{voron: {{}}}}}}, rest: {{hosts: {{other: {{}}}}}}}}}}\n")
    invs = "  - {name: homelab, path: inventories/homelab}\n"
    if two:
        (repo / "inventories/fleet").mkdir(parents=True)
        (repo / "inventories/fleet/hosts.yml").write_text(f"all: {{{local}, hosts: {{mac-1: {{}}}}}}\n")
        invs = "  - {name: fleet, path: inventories/fleet}\n" + invs
    (repo / "ferry.yaml").write_text(
        f"inventories:\n{invs}policy:\n  check_mode_false_allow: ['roles/printer_guard/**']\n"
        "apply:\n  max_plan_age_hours: 24\n")


def change(kind, repo, tmp_path, *files, setup=None, **kw):
    """The change on one code host, with real ansible: `runs` are the playbook runs (not the resolver)."""
    tree(repo, **kw)
    if setup:
        setup()
    s = Side(kind, repo, tmp_path)
    s.runs, s.posted = [], []

    class Recorder(AnsibleRunner):
        def run(self, req):
            if not req.playbook.endswith("resolve_limit.yml"):
                s.runs.append(req)
            return super().run(req)

    s.svc.runner_factory = lambda checkout, marker, env: Recorder(checkout, marker, env=env, echo=lambda _: None)
    s.svc.settings.commit_status = True
    files = files or ("ferry.yaml",)  # every host

    def status(q, d):
        s.posted.append((d.get("context") or d.get("name"), d["state"], d["description"]))
        return 201, d
    if s.gitlab:
        s.w.gl.routes[("GET", f"{GL_MR}/diffs")] = [{"old_path": f, "new_path": f} for f in files]
        s.w.gl.routes[("POST", f"{GL_P}/statuses/{s.w.sha}")] = status
    else:
        s.w.gh.routes[("GET", f"{R}/pulls/1/files")] = [{"filename": f} for f in files]
        s.w.gh.routes[("POST", f"{R}/statuses/{s.w.sha}")] = status
    return s


def go(s, command):
    s.say(command)
    return s.one()


def approve(s):
    s.approve()
    if s.gitlab:
        s.w.approved_by[-1]["approved_at"] = "2026-11-20T12:05:00Z"  # after the head arrived


def gate(s, inv="homelab"):
    return [(state, text) for name, state, text in s.posted if name == f"ferry/apply: {inv}"][-1]


@pytest.mark.parametrize("option,facts", [
    ("--tags TYPO", False), ("--tags TYPO", True), ("--skip-tags dns", False), ("--skip-tags dns", True),
    ("--limit other", False)])  # `other` is in the inventory, but in no play
def test_a_selection_that_matches_nothing_never_turns_apply_green(kind, repo, tmp_path, option, facts):
    s = change(kind, repo, tmp_path, facts=facts)
    assert go(s, f"/ferry plan {option}")["ok"]
    state, text = gate(s)
    assert state == "pending" and f"planned only with `{option}`" in text and text.endswith(LEFT)
    body = s.said[-1]["body"]
    flag, value = option.split()
    assert "No task matched this selection:** " + f"`{flag}` `{value}`" in body and "plan the whole change" in body

    # A bare apply neither skips it as done nor runs it, approved or not.
    planned = len(s.runs)
    assert not go(s, "/ferry apply")["ok"]
    approve(s)
    for command in ("/ferry apply", "/ferry apply homelab"):
        out = go(s, command)["inventories"]["homelab"]
        [why] = out["reasons"]
        assert not out["ok"] and why.startswith("no task matched") and why.endswith(LEFT)
        assert gate(s)[0] in ("failure", "failed") and gate(s)[1] == f"refused: {why}"
        assert why in s.said[-1]["body"]
    assert len(s.runs) == planned

    # The whole change, planned: its task shows, and it applies.
    assert go(s, "/ferry plan")["ok"]
    assert gate(s) == ("pending", "planned; not applied yet")
    assert "No task matched" not in s.said[-1]["body"]
    assert go(s, "/ferry apply")["ok"] and gate(s)[0] == "success"


def test_a_partial_plan_takes_back_an_earlier_nothing_to_apply(kind, repo, tmp_path):
    """The whole inventory is empty for the play: green without a selection, as ever (#117), and not
    with one, which ferry can't tell from a mistyped tag."""
    s = change(kind, repo, tmp_path, hosts="macs")
    assert go(s, "/ferry plan")["ok"] and gate(s) == NOTHING
    assert go(s, "/ferry apply")["ok"] and gate(s) == NOTHING
    assert go(s, "/ferry plan --tags dns")["ok"] and gate(s)[0] == "pending"
    assert not go(s, "/ferry apply")["ok"]
    assert go(s, "/ferry plan")["ok"] and gate(s) == NOTHING


def test_a_selection_that_matches_plans_and_applies_as_before(kind, repo, tmp_path):
    s = change(kind, repo, tmp_path, facts=True)
    assert go(s, "/ferry plan --tags dns")["ok"]
    assert gate(s) == ("pending", "planned; not applied yet")
    assert "No task matched" not in s.said[-1]["body"]
    approve(s)
    assert go(s, "/ferry apply")["ok"]
    assert gate(s) == ("success", f"applied by {s.first}")  # what an applied selection means: unchanged here


NOOPS = [
    ("printers", "README.md"),  # no file of the change concerns a host
    ("'printers:!voron'", ROLE),  # the play's own pattern, resolved: no host (#120)
    ("macs", ROLE),  # a plain pattern Ansible finds no host for (#151)
]


@pytest.mark.parametrize("hosts,file", NOOPS)
@pytest.mark.parametrize("option", ["", " --tags dns", " --tags TYPO"])
def test_a_change_without_a_host_has_nothing_to_apply_whatever_the_selection(kind, repo, tmp_path, hosts, file, option):
    s = change(kind, repo, tmp_path, file, hosts=hosts)
    assert go(s, "/ferry plan" + option)["ok"]
    assert gate(s) == NOTHING
    body = s.said[-1]["body"]
    assert "Nothing to plan: no host is affected by this change" in body and "No task matched" not in body
    assert ("whatever the selection" in body) == bool(option)
    ran = len(s.runs)
    out = go(s, "/ferry apply")  # no approval: skipped, not checked
    assert out["inventories"]["homelab"] == {"ok": True, "reasons": ["nothing to apply: its plan matched no hosts"]}
    assert gate(s) == NOTHING and len(s.runs) == ran


def test_two_inventories_one_without_a_host_and_a_mistyped_tag(kind, repo, tmp_path):
    s = change(kind, repo, tmp_path, ROLE, two=True)
    assert go(s, "/ferry plan --tags TYPO")["ok"]
    assert gate(s, "fleet") == NOTHING and gate(s)[0] == "pending"
    approve(s)
    out = go(s, "/ferry apply")
    assert not out["ok"] and out["inventories"]["fleet"]["ok"] and not out["inventories"]["homelab"]["ok"]
    assert gate(s, "fleet") == NOTHING and gate(s)[0] in ("failure", "failed")

    # The right tag: the first inventory doesn't hold up the second (#117).
    assert go(s, "/ferry plan --tags dns")["ok"]
    assert go(s, "/ferry apply")["ok"]
    assert gate(s, "fleet") == NOTHING and gate(s)[0] == "success"


# ---- the engine and the record ---------------------------------------------------------------------

def record(**kw):
    return {"clean": True, "sha": SHA, "config": "c", "counts": {"hosts": 0}, **kw}


@pytest.mark.parametrize("selection", [{"tags": "x"}, {"skip_tags": "x"}, {"user_limit": "x", "run_limit": "x"}])
def test_the_record_of_a_partial_plan(selection):
    assert matched_no_hosts(record()) and not matched_nothing(record())
    old = record(**selection)  # as 0.18.2 wrote it, before `no_task`
    assert matched_nothing(old) and not matched_no_hosts(old) and not nothing_to_apply(old, SHA, "c", True)
    facts_only = record(counts={"hosts": 2}, no_task=True, **selection)
    assert matched_nothing(facts_only) and not nothing_to_apply(facts_only, SHA, "c", True)
    noop = record(noop=True, **selection)
    assert matched_no_hosts(noop) and not matched_nothing(noop) and nothing_to_apply(noop, SHA, "c")
    for other in (record(counts={"hosts": 2}, **selection), {**old, "clean": False}):
        assert not matched_nothing(other) and not matched_no_hosts(other)


def test_a_status_from_the_record_alone_is_pending_too(kind, repo, tmp_path):
    s = change(kind, repo, tmp_path)
    s.svc._plan_status(s.w.sha, "homelab", Outcome(True, "plan", extra=record(tags="x")))
    state, text = gate(s)
    assert state == "pending" and text.startswith("no task matched") and text.endswith(LEFT)


def engine(repo, runner, vcs, key=None):
    (repo / "ferry.yaml").write_text((repo / "ferry.yaml").read_text() + "  min_approvals: 0\n")
    cfg = config.load(repo / "ferry.yaml")
    return Engine(cfg, repo, runner, vcs, MemoryLocks(), Redactor(["s3cret"], [], [], environ={}), marker_key=key)


def facts_run(*more):
    event = json.loads(ev_result("voron", "Gathering Facts", "ok"))
    return ([json.dumps({**event, "action": "gather_facts"}), *more, ev_stats(voron=stats())], 0)


@pytest.mark.parametrize("task,matched", [
    (None, False), (ev_result("voron", "Write dns", "ok"), True), (ev_result("voron", "Write dns", "skipped"), True)])
def test_only_a_plays_own_fact_gathering_counts_as_no_task(repo, task, matched):
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=["ferry.yaml"])
    run = facts_run(*([task] if task else []))
    out = engine(repo, FakeRunner(run), vcs).plan(1, SHA, "pip", tags="dns")
    assert out.ok and matched_nothing(out.extra) == (not matched) and bool(out.reasons) == (not matched)


def test_a_plan_without_a_selection_that_only_gathers_facts_is_as_before(repo):
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=["ferry.yaml"])
    out = engine(repo, FakeRunner(facts_run()), vcs).plan(1, SHA, "pip")
    assert out.ok and not out.reasons and "no_task" not in out.extra


def test_the_reason_fits_a_status_is_redacted_and_stays_in_its_code_span():
    red = Redactor(["s3cret"], [], [], environ={})
    meta = {"user_limit": "all:!" + "h" * 200, "tags": "a" * 1000, "skip_tags": "b" * 1000}
    why = render.partial_reason(meta, red)
    assert len(f"refused: {why}") <= 140 and why.endswith(LEFT)
    assert "s3cret" not in render.partial_reason({"tags": "s3cret"}, red) + render.nothing_matched({"tags": "s3cret"}, red)
    assert render.partial_reason({"user_limit": "`<!-- [x](/y)`"}, red).count("`") == 2


# ---- the CI driver ---------------------------------------------------------------------------------

@pytest.mark.parametrize("selection", ["--tags=TYPO", "--skip-tags=dns", "--limit=other"])
def test_the_ci_driver_says_the_same_and_its_apply_job_fails(repo, monkeypatch, capsys, tmp_path, selection):
    tree(repo, facts=True)
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=["ferry.yaml"])
    eng = engine(repo, AnsibleRunner(repo, "BUSY", echo=lambda _: None), vcs)
    monkeypatch.setattr(cli, "build_engine", lambda args: eng)
    monkeypatch.setattr(cli, "_mr_args", lambda args: (1, SHA, "james"))
    for name in ("CI_PIPELINE_SOURCE", "FERRY_LIMIT", "FERRY_TAGS", "FERRY_SKIP_TAGS"):
        monkeypatch.delenv(name, raising=False)
    summary = tmp_path / "plan.json"
    assert cli.main(["plan", selection, "--summary", str(summary)]) == 0
    why = f"planned only with `{selection.replace('=', ' ')}`; {LEFT}"
    assert f"ferry plan: no task matched, {why}" in capsys.readouterr().err
    assert why in json.loads(summary.read_text())["reasons"][0]
    assert cli.main(["apply"]) == 1
    said = capsys.readouterr()
    assert why in said.err and "ferry apply: FAILED" in said.out
    assert cli.main(["plan"]) == 0 and cli.main(["apply"]) == 0


def test_the_ci_driver_still_applies_a_change_without_a_host(repo, monkeypatch, capsys):
    tree(repo)
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=["README.md"])
    eng = engine(repo, FakeRunner(), vcs)
    monkeypatch.setattr(cli, "build_engine", lambda args: eng)
    monkeypatch.setattr(cli, "_mr_args", lambda args: (1, SHA, "james"))
    monkeypatch.delenv("CI_PIPELINE_SOURCE", raising=False)
    assert cli.main(["plan", "--tags=dns"]) == 0 and cli.main(["apply"]) == 0
    assert "no task matched" not in capsys.readouterr().err


@pytest.mark.parametrize("facts", [False, True], ids=["no-facts", "facts"])
@pytest.mark.parametrize("projects", ["default", "named", "batch"])
@pytest.mark.parametrize("option", [
    ("--tags", "TYPO"), ("--skip-tags", "dns,users"), ("--limit", "other"), ("--tags", "dns"), (),
], ids=["typo", "skip", "limit", "match", "full"])
def test_project_selection_matrix(repo, tmp_path, monkeypatch, capsys, facts, projects, option):
    """Run each distinct playbook/selection once, then replay its events on both hosts and in CI."""
    records = {}

    class Replay(AnsibleRunner):
        def run(self, req):
            key = req.playbook, req.limit, req.tags, req.skip_tags
            if key not in records:
                records[key] = super().run(req)
            return deepcopy(records[key])

    source = repo
    def setup():
        for filename, tag in (("site.yml", "dns"), ("users.yml", "users")):
            (repo / filename).write_text(
                f"- hosts: printers\n  gather_facts: {str(facts).lower()}\n"
                "  gather_subset: ['!all', '!min']\n  tasks:\n"
                f"    - debug: {{msg: {tag}}}\n      tags: [{tag}]\n      changed_when: true\n")
        if projects != "default":
            path = repo / "ferry.yaml"
            extra = "  - {name: users, path: users.yml}\n" if projects == "batch" else ""
            path.write_text("playbooks:\n  - {name: site, path: site.yml}\n" + extra + path.read_text())

    names = {"default": [None], "named": ["site"], "batch": ["site", "users"]}[projects]
    selected = ["-p", "site"] if projects == "named" else []
    plan_args = selected + list(option)
    expected = {}
    for backend in ("github", "gitlab"):
        work = tmp_path / backend
        work.mkdir()
        repo = copytree(source, work / "repo", ignore=ignore_patterns("github", "gitlab"))
        s = change(backend, repo, work, facts=facts, setup=setup)
        s.svc.runner_factory = lambda checkout, marker, env: Replay(checkout, marker, env=env, echo=lambda _: None)
        inventory = yaml.safe_load((repo / "inventories/homelab/hosts.yml").read_text())["all"]["children"]
        for name in names:
            play, = yaml.safe_load((repo / f"{name or 'site'}.yml").read_text())
            hosts = set(inventory[play["hosts"]]["hosts"])
            tasks = play["tasks"]
            flag, value = option or (None, "")
            tags = set(value.split(","))
            if flag == "--tags":
                tasks = [task for task in tasks if tags.intersection(task["tags"])]
            elif flag == "--skip-tags":
                tasks = [task for task in tasks if not tags.intersection(task["tags"])]
            elif flag == "--limit":
                hosts &= {value}
            expected[name] = not (hosts and tasks)

        start = len(s.said)
        assert go(s, " ".join(["/ferry", "plan", *plan_args]))["ok"]
        observed = s.svc.state.safety_rows("plan_hosts")
        assert {row.get("playbook") for row in observed} == set(names)
        comments = [note["body"] for note in s.said[start:]]
        assert sum("No task matched this selection" in body for body in comments) == sum(expected.values())
        state, reason = gate(s)
        assert state == "pending"
        if projects == "default":
            assert ("no task matched" in reason) == expected[None]
        else:
            assert reason == "not applied: " + ", ".join(names)
        approve(s)
        apply_args = [[], *([["-p", name] for name in names] if projects != "default" else [])]
        for apply in apply_args:
            failed = expected[apply[-1]] if apply else any(expected.values())
            out = go(s, " ".join(["/ferry", "apply", *apply]))
            assert out["ok"] is not failed
            if failed:
                assert "no task matched" in str(out) and LEFT in str(out)
                assert any("no task matched" in note["body"] and LEFT in note["body"] for note in s.said)

    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=["ferry.yaml"])
    vcs.developers.add("operator")
    eng = engine(repo, Replay(repo, "BUSY", echo=lambda _: None), vcs)
    monkeypatch.setattr(cli, "build_engine", lambda args: eng)
    monkeypatch.setattr(cli, "_mr_args", lambda args: (1, SHA, "operator"))
    for var in ("CI_PIPELINE_SOURCE", "FERRY_PLAYBOOK", "FERRY_LIMIT", "FERRY_TAGS", "FERRY_SKIP_TAGS"):
        monkeypatch.delenv(var, raising=False)
    assert cli.main(["plan", *plan_args]) == 0
    assert ("no task matched" in capsys.readouterr().err) == any(expected.values())
    assert cli.main(["apply", *selected]) == int(any(expected.values()))
    assert ("no task matched" in capsys.readouterr().err) == any(expected.values())
