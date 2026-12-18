"""A ferry.yaml change that touches only display settings (`report`) doesn't widen the plan (#150).

Under `ferry serve`, the engine's config is the default branch's ferry.yaml and its repo is the
change's head. When the head's parsed config differs from the default branch's only in `report`,
ferry.yaml counts as ignored for scope; any other difference (or a file that doesn't load) keeps
today's "everything" scope. The CLI driver reads ferry.yaml from the head itself, so it keeps
today's behaviour.
"""

from fakes import FakeRunner, FakeVCS
from ferry import config
from ferry.engine import Engine
from ferry.locks import MemoryLocks

SHA = "c0ffee" + "0" * 34
BASE = (
    "inventories:\n"
    "  - {name: homelab, path: inventories/homelab}\n"
    "policy:\n"
    "  check_mode_false_allow: [\"roles/printer_guard/**\"]\n"
    "apply:\n"
    "  max_plan_age_hours: 24\n"
)


def engine(repo, head_yaml, from_default=True):
    base = config.load(repo / "ferry.yaml")  # the default branch's
    (repo / "ferry.yaml").write_text(head_yaml)  # the change's head
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=["ferry.yaml", "docs/x.md"])
    runner = FakeRunner()
    eng = Engine(base, repo, runner, vcs, MemoryLocks(), config_from_default_branch=from_default)
    return eng, vcs, runner


def test_report_only_change_is_ignored_and_the_plan_is_a_noop(repo):
    (repo / "ferry.yaml").write_text(BASE)
    eng, vcs, runner = engine(repo, BASE + "# classes for the report\nreport:\n  classes: [printers, pis]\n")
    sc = eng.scope_for(["ferry.yaml", "docs/x.md"], "homelab")
    assert not sc.everything and sc.empty
    assert ("ferry.yaml", "ignored: only display settings (report) changed") in sc.reasons
    out = eng.plan(1, SHA, "pip")
    assert out.ok and runner.requests == [] and out.extra["noop"]
    assert "Nothing to plan" in vcs.notes[1][-1].body


def test_report_and_other_keys_changed_plans_everything(repo):
    (repo / "ferry.yaml").write_text(BASE)
    eng, _, _ = engine(repo, BASE.replace("24", "12") + "report:\n  classes: [printers]\n")
    sc = eng.scope_for(["ferry.yaml"], "homelab")
    assert sc.everything
    assert ("ferry.yaml", "not a known host/group/role file") in sc.reasons


def test_non_report_change_plans_everything(repo):
    (repo / "ferry.yaml").write_text(BASE)
    eng, _, _ = engine(repo, BASE + "scope:\n  roles_dir: roles\n  ignore: [\"*.md\"]\n")
    assert eng.scope_for(["ferry.yaml"], "homelab").everything


def test_formatting_only_change_counts_as_no_effective_change(repo):
    (repo / "ferry.yaml").write_text(BASE)
    eng, _, _ = engine(repo, "# reformatted\n" + BASE)
    assert eng.scope_for(["ferry.yaml"], "homelab").empty


def test_an_unloadable_or_deleted_head_config_plans_everything(repo):
    (repo / "ferry.yaml").write_text(BASE)
    eng, _, _ = engine(repo, BASE + "report:\n  classes: nope\n")
    assert eng.scope_for(["ferry.yaml"], "homelab").everything
    (repo / "ferry.yaml").unlink()
    assert eng.scope_for(["ferry.yaml"], "homelab").everything


def test_without_a_default_branch_config_nothing_changes(repo):
    """The CLI driver: cfg comes from the head itself, so it can't tell what changed."""
    (repo / "ferry.yaml").write_text(BASE)
    eng, _, _ = engine(repo, BASE + "report:\n  classes: [printers]\n", from_default=False)
    assert eng.scope_for(["ferry.yaml"], "homelab").everything
