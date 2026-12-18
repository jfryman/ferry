"""`/ferry plan --limit PATTERN` (#102): validation, resolution, the plan/apply match, rendering."""

import textwrap

import pytest

from fakes import FakeRunner, FakeVCS, ev_result, ev_stats, resolve_run, stats
from ferry import config, limits, render
from ferry.engine import Engine
from ferry.locks import MemoryLocks
from ferry.runner import AnsibleRunner
from ferry.sanitize import Redactor
from ferry.webhook import COMMAND_RE, command_groups, parse_note_event

SHA = "c0ffee" + "0" * 34
SHA2 = "beef00" + "0" * 34
NOW = 1_800_000_000.0
EVERYTHING = ["ferry.yaml"]  # a change to ferry.yaml plans every host
HOSTS = ["dns-1", "printer-1", "printer-2"]


def plan_run(hosts=("dns-1", "printer-1"), down=()):
    evs = [ev_result(h, "Write chrony.conf", "changed", role="chrony") for h in hosts]
    evs += [ev_result(h, "Gathering Facts", "unreachable", msg="no route to host") for h in down]
    st = {h: stats(ok=3, changed=1) for h in hosts}
    st.update({h: stats(ok=0, unreachable=1) for h in down})
    return (evs + [ev_stats(**st)], 4 if down else 0)


@pytest.fixture
def env(repo):
    (repo / "ferry.yaml").write_text((repo / "ferry.yaml").read_text() + "  min_approvals: 0\n")
    cfg = config.load(repo / "ferry.yaml")
    vcs = FakeVCS()
    locks = MemoryLocks()
    red = Redactor(cfg.redact.patterns, cfg.redact.env_vars, cfg.redact.sensitive_paths, environ={})

    def make(*runs):
        runner = FakeRunner(*runs)
        return Engine(cfg, repo, runner, vcs, locks, red, lambda: NOW), runner

    return vcs, make


def last_marker(vcs, cr=1):
    return render.trusted_marker(vcs.notes[cr][-1].body)


# ---- the pattern ---------------------------------------------------------------------------------

@pytest.mark.parametrize("pattern", ["printer-1", "all:!printer-2", "all,!printer-2", "printers:&lab",
                                     "web[1:3]", "~(dns|ntp)-\\d+", "*.example.com"])
def test_ansible_patterns_pass_the_character_check(pattern):
    assert limits.problem(pattern) is None


@pytest.mark.parametrize("pattern,why", [
    ("", "empty"), ("@/etc/passwd", "no `@` limit files"), ("{{ lookup('pipe','id') }}", "no templates"),
    ("a b", "no spaces"), ("-x", "start with `-`"), ("a`b", "may only use"), ("<!--x", "may only use"),
    ("a" * 300, "longer than"), ("all;rm", "may only use")])
def test_bad_patterns_are_refused(pattern, why):
    assert why in limits.problem(pattern)


def test_comment_syntax():
    def parse(text):
        m = COMMAND_RE.match(text)
        return m and command_groups(m)
    assert parse("/ferry plan --limit 'all:!printer-2'") == ("plan", None, None, "all:!printer-2")
    assert parse('/ferry plan homelab --limit="printer-1" --sha abcdef12') == \
        ("plan", "homelab", "abcdef12", "printer-1")
    assert parse("/ferry plan --sha abcdef12 --limit x") == ("plan", None, "abcdef12", "x")
    assert parse("/ferry plan") == ("plan", None, None, None)
    assert parse("/ferry apply --limit x") == ("apply", None, None, "x")  # parsed, then refused
    assert parse("/ferry plan --limit") is None and parse("/ferry plan --limit a b") is None


def test_the_ci_listener_never_triggers_an_apply_with_a_limit():
    note = {"object_kind": "note", "user": {"username": "alice"},
            "object_attributes": {"noteable_type": "MergeRequest", "note": "/ferry apply --limit x"},
            "merge_request": {"iid": 1, "state": "opened", "source_branch": "f", "source_project_id": 1,
                              "target_project_id": 1}}
    assert parse_note_event(note, "ferry") is None
    note["object_attributes"]["note"] = "/ferry plan --limit 'all:!printer-2'"
    assert parse_note_event(note, "ferry").limit == "all:!printer-2"


def test_run_limit_takes_the_shorter_form():
    assert limits.run_limit(None, ["dns-1", "dns-2", "printer-1"], ["printer-2"]) == "all,!printer-2"
    assert limits.run_limit(None, ["a", "b"], ["printer-2"]) == "a,b"
    assert limits.run_limit(["printers"], ["voron"], ["printer-2", "x1", "x2"]) == "voron"


# ---- Ansible resolves it (a real ansible-playbook run, like the plan's) -------------------------

@pytest.fixture
def inventory(tmp_path):
    (tmp_path / "inv.yml").write_text(textwrap.dedent("""
        all:
          children:
            printers: {hosts: {printer-2: {}, printer-1: {}}}
            dns: {hosts: {dns-1: {}}}
    """))
    return AnsibleRunner(tmp_path, "BUSY", echo=lambda line: None)


@pytest.mark.parametrize("pattern,scope,hosts,excluded,run_limit", [
    ("all:!printer-2", None, ["dns-1", "printer-1"], ["printer-2"], "all,!printer-2"),
    ("all:!printer-2", ["printers"], ["printer-1"], ["printer-2"], "printer-1"),
    ("printers:&printer-1*", None, ["printer-1"], ["dns-1", "printer-2"], "printer-1"),
])
def test_ansible_resolves_the_pattern(inventory, capsys, pattern, scope, hosts, excluded, run_limit):
    res = limits.resolve(inventory, "inv.yml", pattern, scope, "homelab")
    assert (res.refusal, res.hosts, res.excluded, res.run_limit) == (None, hosts, excluded, run_limit)


def test_a_pattern_matching_no_host_is_refused(inventory, capsys):
    res = limits.resolve(inventory, "inv.yml", "nosuchhost", None, "homelab")
    assert "matches no host in inventory `homelab`" in res.refusal and not res.run_limit
    res = limits.resolve(inventory, "inv.yml", "dns-1", ["printers"], "homelab")
    assert "none of the hosts this change affects" in res.refusal


def test_a_broken_inventory_is_refused(inventory, tmp_path, capsys):
    (tmp_path / "inv.yml").write_text("all: [not, an, inventory\n")
    res = limits.resolve(inventory, "inv.yml", "all", None, "homelab")
    assert res.refusal and not res.run_limit


# ---- plan and apply -------------------------------------------------------------------------------

def test_a_limited_plan_is_clean_without_the_excluded_host(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, runner = make(resolve_run(["dns-1", "printer-1"], HOSTS), plan_run())
    out = eng.plan(1, SHA, "pip", limit="all:!printer-2")
    assert out.ok
    resolve_req, plan_req = runner.requests
    assert resolve_req.playbook.endswith("resolve_limit.yml") and resolve_req.check and resolve_req.limit is None
    assert plan_req.limit == "all,!printer-2" and plan_req.check
    body = vcs.notes[1][-1].body
    assert "all hosts, limited to `all:!printer-2`" in body
    assert "⏭️ 1 host(s) excluded by the limit" in body and "printer-2" in body
    assert "✅ plan is clean" in body and "1 host(s) excluded by the limit" in body
    kind, meta = last_marker(vcs)
    assert meta["user_limit"] == "all:!printer-2" and meta["run_limit"] == "all,!printer-2" and meta["clean"]


def test_without_the_limit_the_down_host_makes_the_plan_unclean_and_says_how(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, _ = make(plan_run(down=["printer-2"]))
    assert not eng.plan(1, SHA, "pip").ok
    eng, _ = make()
    out = eng.apply(1, SHA, "james")
    assert any("--limit 'all:!HOST'" in r for r in out.reasons)


def test_apply_uses_exactly_the_planned_limit(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, _ = make(resolve_run(["dns-1", "printer-1"], HOSTS), plan_run())
    eng.plan(1, SHA, "pip", limit="all:!printer-2")
    eng, runner = make(plan_run())
    out = eng.apply(1, SHA, "james")
    assert out.ok, out.reasons
    [req] = runner.requests
    assert req.limit == "all,!printer-2" and not req.check
    assert "Limited to `all:!printer-2`, as planned." in vcs.notes[1][-1].body
    kind, meta = last_marker(vcs)
    assert kind == "apply" and meta["run_limit"] == "all,!printer-2"


def test_a_new_push_drops_back_to_every_host(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, _ = make(resolve_run(["dns-1", "printer-1"], HOSTS), plan_run())
    eng.plan(1, SHA, "pip", limit="all:!printer-2")
    vcs.crs[1].head_sha = SHA2  # a push; its automatic plan has no limit
    eng, runner = make(plan_run())
    assert eng.plan(1, SHA2, "pip").ok
    assert runner.requests[0].limit is None and "user_limit" not in last_marker(vcs)[1]
    eng, runner = make(plan_run())
    assert eng.apply(1, SHA2, "james").ok
    assert runner.requests[0].limit is None


def test_a_zero_match_limit_is_refused_and_nothing_runs(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, runner = make(resolve_run([], HOSTS))
    out = eng.plan(1, SHA, "pip", limit="nosuchhost")
    assert not out.ok and len(runner.requests) == 1  # only the resolve: no plan run
    body = vcs.notes[1][-1].body
    assert "refused" in body and "matches no host" in body and "ferry:plan" not in body
    eng, _ = make()
    assert any("no ferry plan" in r for r in eng.apply(1, SHA, "james").reasons)


def test_a_failed_resolve_is_refused(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, runner = make(([ev_stats()], 4))
    out = eng.plan(1, SHA, "pip", limit="all:!printer-2")
    assert not out.ok and "couldn't resolve the limit" in out.reasons[0] and len(runner.requests) == 1


def test_a_bad_pattern_never_reaches_ansible(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, runner = make()
    out = eng.plan(1, SHA, "pip", limit="@/etc/shadow")
    assert not out.ok and runner.requests == [] and "limit files" in out.reasons[0]


def test_a_limited_plan_marker_without_its_run_limit_is_refused(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, _ = make(plan_run())
    eng.plan(1, SHA, "pip")
    _, meta = last_marker(vcs)
    meta["user_limit"] = "all:!printer-2"  # as an older or damaged marker might look
    vcs.post_note(1, "### ferry plan\n\n" + render.marker("plan", meta))
    eng, runner = make()
    out = eng.apply(1, SHA, "james")
    assert any("limit can't be read" in r for r in out.reasons) and runner.requests == []


def test_a_noop_change_records_the_limit_and_runs_nothing(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=["README.md"])
    eng, runner = make()
    assert eng.plan(1, SHA, "pip", limit="all:!printer-2").ok and runner.requests == []
    assert last_marker(vcs)[1]["user_limit"] == "all:!printer-2"


def test_drift_ignores_plan_limits(env):
    vcs, make = env
    vcs.add_cr(1, SHA, files=EVERYTHING)
    eng, _ = make(resolve_run(["dns-1", "printer-1"], HOSTS), plan_run())
    eng.plan(1, SHA, "pip", limit="all:!printer-2")
    eng, runner = make(plan_run())
    eng.drift(SHA, write_report=False)
    assert runner.requests[0].limit is None


# ---- escaping -----------------------------------------------------------------------------------

def test_the_limit_is_shown_as_code_and_a_redacted_one_as_text(repo):
    cfg = config.load(repo / "ferry.yaml")
    red = Redactor([r"sekrit\w*"], [], [], environ={})
    from ferry.scope import Scope
    body = render.plan_comment("homelab", SHA, Scope(everything=True), None,
                               {"user_limit": "all:!a|b"}, red, 60000)
    assert "limited to `all:!a|b`" in body
    body = render.plan_comment("homelab", SHA, Scope(everything=True), None,
                               {"user_limit": "sekrit1"}, red, 60000)
    assert "sekrit1" not in body.rsplit("\n", 1)[0]  # the hidden marker keeps what it records
    # A pattern that fails the character check (only possible from a forged call) is escaped text.
    body = render.plan_comment("homelab", SHA, Scope(everything=True), None,
                               {"user_limit": "`<!-- x"}, red, 60000)
    shown = body.rsplit("\n", 1)[0]
    assert "`<!--" not in shown and "&#96;" in shown
    ack = render.ack_comment("plan", "homelab", SHA, "queued", 1, limit="all:!printer-2")
    assert "--limit `all:!printer-2`" in ack
    assert "x`y" not in render.ack_comment("plan", None, SHA, "queued", 1, limit="x`y")
