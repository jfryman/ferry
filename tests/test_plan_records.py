"""Plan records across ferry versions: #81 (an update of ferry isn't a change of ferry.yaml) and #116 (an
applier refuses a record it doesn't fully understand). tests/data/plan_records.json holds records that 0.18.2
and 0.19.0 wrote with their own code."""

import dataclasses
import json
from pathlib import Path

import pytest
from fakes import FakeRunner, FakeVCS, ev_result, ev_stats, resolve_run, stats

import ferry
from ferry import config, render
from ferry.engine import Engine, nothing_to_apply, unchanged
from ferry.locks import MemoryLocks

OLD = json.loads((Path(__file__).parent / "data/plan_records.json").read_text())
SHA = "c0ffee" + "0" * 34
NOW = 1_800_000_000.0
KEY = b"example key"
DNS, NTP = (f"inventories/homelab/host_vars/{h}.yml" for h in ("dns-1", "ntp-1"))


def run(changed=1):
    return ([ev_result("dns-1", "Write chrony.conf", "changed" if changed else "ok", role="chrony"),
             ev_stats(**{"dns-1": stats(ok=5, changed=changed)})], 0)


def world(repo, *runs, files=(DNS,), key=KEY):
    vcs = FakeVCS()
    vcs.add_cr(1, SHA, files=list(files))
    vcs.approvals[1] = ["james"]
    runner = FakeRunner(*runs)
    eng = Engine(config.load(repo / "ferry.yaml"), repo, runner, vcs, MemoryLocks(), clock=lambda: NOW, marker_key=key)
    return eng, vcs, runner


def record(vcs):
    return next(m for k, m in (render.trusted_marker(n.body, KEY) or ("", {}) for n in reversed(vcs.notes[1])) if k == "plan")


def post(vcs, meta, key=KEY):
    vcs.post_note(1, "a plan\n\n" + render.marker("plan", {k: v for k, v in meta.items() if k != "mac"}, key))


def add_key(monkeypatch, cls, name, fld):
    """`cls` as a later ferry would have it: with one more ferry.yaml key."""
    new = dataclasses.make_dataclass(cls.__name__, [(name, object, fld)], bases=(cls,))
    monkeypatch.setattr(config, cls.__name__, new)
    return new


# ---- #81 ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("version", ["0.18.2", "0.19.0"])
@pytest.mark.parametrize("yaml", ["small", "full"])
@pytest.mark.parametrize("kind", ["plain", "tags", "limit", "deferred"])
def test_a_plan_of_an_older_ferry_applies_as_it_was_planned(repo, version, yaml, kind):
    """Also the guard for new ferry.yaml keys: if this fails with "effective config changed", a key was added
    without config.later(), and every open plan would be refused after the update."""
    if yaml == "full":
        (repo / "ferry.yaml").write_text(OLD["ferry_yaml_full"])
    eng, vcs, runner = world(repo, run(), files=[DNS] if kind in ("plain", "tags") else [DNS, NTP])
    vcs.post_note(1, OLD[version][f"{yaml}/{kind}"])
    out = eng.apply(1, SHA, "james")
    assert out.ok, out.reasons
    [req] = runner.requests
    assert (req.limit, req.tags, req.check) == {
        "plain": ("dns-1", None, False), "tags": ("dns-1", "dns", False),
        "limit": ("dns-1", None, False), "deferred": ("dns-1,ntp-1,!dns-1", None, False)}[kind]


@pytest.mark.parametrize("cls", [config.ApplyConfig, config.InventoryConfig])
def test_a_new_key_with_its_default_keeps_plans_valid(repo, monkeypatch, cls):
    eng, vcs, runner = world(repo, run())
    assert eng.plan(1, SHA, "pip").ok
    new = add_key(monkeypatch, cls, "shiny", config.later([]))
    cfg = config.load(repo / "ferry.yaml")
    if new.__name__ == "ApplyConfig":
        cfg.apply = new(**dataclasses.asdict(cfg.apply))
    said = dataclasses.asdict(cfg)
    assert "shiny" in {**said["apply"], **said["inventories"][0]}
    eng.cfg = cfg
    runner.queue.append(run())
    out = eng.apply(1, SHA, "james")
    assert out.ok, out.reasons


def test_a_new_key_counts_once_it_is_set_or_its_default_changes():
    digest = {}
    for name, fld in {"unset": config.later(False), "changed default": config.later(False, default=True),
                      "undeclared": dataclasses.field(default=False)}.items():
        new = dataclasses.make_dataclass("Config", [("shiny", bool, fld)], bases=(config.Config,))
        digest[name] = new().digest()
        digest[name + ", set"] = new(shiny=1).digest()  # 1 == True, and still another value
    old = config.Config().digest()
    assert digest.pop("unset") == old
    assert old not in digest.values()


def test_an_update_that_reads_the_same_file_differently_says_so(repo, monkeypatch):
    eng, vcs, runner = world(repo, run())
    assert eng.plan(1, SHA, "pip").ok
    monkeypatch.setattr(render, "__version__", "9.9.9")
    eng.cfg.guard.busy_marker = "ANOTHER_DEFAULT"
    out = eng.apply(1, SHA, "james")
    assert out.reasons == [f"ferry was updated since the plan (made by {ferry.__version__}, this is 9.9.9) and reads "
                           "the same ferry.yaml differently: re-run the plan"]
    assert len(runner.requests) == 1


def test_a_real_change_of_ferry_yaml_is_refused_and_named(repo):
    eng, vcs, runner = world(repo, run())
    assert eng.plan(1, SHA, "pip").ok
    text = (repo / "ferry.yaml").read_text()
    (repo / "ferry.yaml").write_text(text + "  min_approvals: 0\n")
    eng.cfg = config.load(repo / "ferry.yaml")
    assert eng.apply(1, SHA, "james").reasons == ["ferry.yaml changed since the plan: re-run the plan"]
    # What was never part of the digest still isn't: display settings, comments.
    (repo / "ferry.yaml").write_text(text + "report: {publish: false}  # quieter\n")
    eng.cfg = config.load(repo / "ferry.yaml")
    runner.queue.append(run())
    assert eng.apply(1, SHA, "james").ok


def test_a_changed_file_refuses_an_old_record_too(repo):
    (repo / "ferry.yaml").write_text((repo / "ferry.yaml").read_text() + "  min_approvals: 0\n")
    eng, vcs, runner = world(repo)
    vcs.post_note(1, OLD["0.19.0"]["small/plain"])
    [why] = eng.apply(1, SHA, "james").reasons  # 0.19.0 didn't note what the file said, so ferry can't tell which
    assert why == "effective config changed since the plan (ferry.yaml or upgrade defaults): re-run the plan"
    assert not runner.requests


@pytest.mark.parametrize("key", ["file_digest", "digest"])
def test_what_is_no_key_is_refused_in_ferry_yaml(repo, key):
    (repo / "ferry.yaml").write_text(f"{key}: x\n")
    with pytest.raises(ValueError, match="unknown key"):
        config.load(repo / "ferry.yaml")


# ---- #116 --------------------------------------------------------------------------------------


def busy():
    d = json.loads(ev_result("dns-1", "guard", "failed", msg="busy"))
    d["defer"] = {"reasons": ["printing"], "until": None}
    return ([json.dumps(d), ev_result("ntp-1", "Write chrony.conf", "changed", role="chrony"),
             ev_stats(**{"dns-1": stats(failures=1), "ntp-1": stats(ok=5, changed=1)})], 2)


@pytest.mark.parametrize("runs,kw,needs", [
    ([run()], {}, None),
    ([run()], {"tags": "dns"}, ["tags"]),
    ([run()], {"skip_tags": "slow"}, ["tags"]),
    ([resolve_run(["dns-1"], ["dns-1", "ntp-1"]), run()], {"limit": "dns-1"}, ["limit"]),
    ([busy()], {}, ["deferred"]),
    ([resolve_run(["dns-1"], ["dns-1", "ntp-1"]), busy()], {"limit": "dns-1", "tags": "dns"}, ["deferred", "limit", "tags"]),
])
def test_a_plan_names_what_its_applier_must_know(repo, runs, kw, needs):
    eng, vcs, runner = world(repo, *runs, files=[DNS, NTP])
    assert eng.plan(1, SHA, "pip", **kw).ok
    assert record(vcs).get("needs") == needs
    assert ("needs" in record(vcs)) == (needs is not None)
    assert render.plan_problem(record(vcs)) is None


@pytest.mark.parametrize("change,why", [
    ({"needs": ["frobnicate"]}, "the latest plan uses `frobnicate`, which this ferry (VERSION) doesn't know: "
                                "update ferry, or re-run the plan"),
    ({"needs": ["tags", "a", "b"], "tags": "dns"}, "the latest plan uses `a`, `b`, which this ferry (VERSION) doesn't "
                                                   "know: update ferry, or re-run the plan"),
    ({"v": 2}, "the latest plan's record has version 2, and this ferry (VERSION) reads up to 1: update ferry, or "
               "re-run the plan"),
    ({"v": "1"}, "latest plan's record can't be read: re-run the plan"),
    ({"v": True}, "latest plan's record can't be read: re-run the plan"),
    ({"needs": "tags"}, "latest plan's list of needed features can't be read: re-run the plan"),
    ({"needs": None}, "latest plan's list of needed features can't be read: re-run the plan"),
    ({"needs": [1]}, "latest plan's list of needed features can't be read: re-run the plan"),
    ({"needs": ["`x` <b>"]}, "latest plan's list of needed features can't be read: re-run the plan"),
    ({"needs": ["tags"]}, "latest plan's `tags` can't be read: re-run the plan"),
    ({"needs": ["deferred"], "deferred": {"dns-1": {}}}, "latest plan's `deferred` can't be read: re-run the plan"),
])
@pytest.mark.parametrize("key", [KEY, None], ids=["serve", "ci"])  # the CI driver signs nothing
def test_an_applier_refuses_what_it_does_not_know(repo, change, why, key):
    eng, vcs, runner = world(repo, run(0), key=key)
    assert eng.plan(1, SHA, "pip").ok
    kind, meta = render.trusted_marker(vcs.notes[1][-1].body, key)
    assert nothing_to_apply(meta, SHA, eng.cfg.digest(), True)  # what it changes is what refuses
    post(vcs, {**meta, **change}, key)
    out = eng.apply(1, SHA, "james")
    assert out.reasons == [why.replace("VERSION", ferry.__version__)]
    assert why.replace("VERSION", ferry.__version__) in vcs.notes[1][-1].body
    assert len(runner.requests) == 1  # the plan's
    # Nor is it passed over as "nothing to apply".
    changed = {**meta, **change}
    assert not unchanged(changed) and not nothing_to_apply(changed, SHA, eng.cfg.digest(), True)
    assert not nothing_to_apply({**changed, "noop": True}, SHA, eng.cfg.digest())


def test_a_forged_needs_breaks_the_signature(repo):
    eng, vcs, _ = world(repo, run())
    assert eng.plan(1, SHA, "pip", tags="dns").ok
    body = vcs.notes[1][-1].body
    assert render.trusted_marker(body, KEY)
    assert render.trusted_marker(body.replace('"needs": ["tags"], ', ""), KEY) is None


def test_a_key_nobody_classified_is_a_need_that_nobody_knows():
    """A new key that narrows an apply can't be forgotten: its own ferry refuses the plan until it is listed in
    PLAN_FEATURES (or, if an applier may ignore it, in PLAN_FACTS)."""
    needs = render.plan_needs({"v": 1, "sha": SHA, "shard": "a"})
    assert needs == ["shard"]
    assert "`shard`" in render.plan_problem({"v": 1, "needs": needs, "shard": "a"})


def test_every_written_plan_key_is_classified(repo):
    from test_cut_off import CutRunner
    from ferry.audit import AuditSink, AuditStore
    from ferry.service import Job, Service

    written = set()
    for runs, kw in (([run()], {}), ([run()], {"tags": "dns"}),
                     ([run()], {"skip_tags": "slow"}),
                     ([resolve_run(["dns-1"], ["dns-1", "ntp-1"]), run()], {"limit": "dns-1"}),
                     ([busy()], {}), ([], {})):
        eng, vcs, _ = world(repo, *runs, files=[DNS, NTP])
        if not runs:
            eng.runner = CutRunner()
        eng.plan(1, SHA, "pip", **kw)
        written.update(record(vcs))

    eng, vcs, _ = world(repo, run())
    store = AuditStore(":memory:", key=KEY)
    eng.audit = AuditSink(store, "https://ferry.example.invalid", "example/ansible")
    eng.cfg.apply.require_up_to_date = True
    vcs.behind[1] = 2
    assert eng.plan(1, SHA, "pip").ok
    audited = record(vcs)
    assert audited["behind"] == 2
    stored = store.get(audited["audit"]["id"])
    assert stored.intact and stored.sha256 == audited["audit"]["sha256"]
    written.update(audited)

    no_hosts = ([], 1, "Specified inventory, host pattern and/or --limit leaves us with no hosts to target.")
    eng, vcs, _ = world(repo, no_hosts)
    assert eng.plan(1, SHA, "pip").ok
    empty = record(vcs)
    assert empty["resolved_empty"] is True and empty["narrow"] == ["dns-1"]
    written.update(empty)

    path = repo / "ferry.yaml"
    path.write_text("playbooks: [{name: site, path: site.yml}]\n" + path.read_text())
    eng, vcs, _ = world(repo, run(), files=[DNS, NTP])
    pair = ("homelab", "site")
    eng.stamp = Service._project_stamp(Job("plan", id=1), *pair, [pair], {},
                                       {"projects": [{"inventory": pair[0], "playbook": pair[1]}],
                                        "completed_projects": []})
    assert eng.plan(1, SHA, "pip", playbook="site").ok
    named = record(vcs)
    assert named["playbook"] == "site" and named["end"] == "ok"
    written.update(named)
    assert not written.difference(render.PLAN_FACTS, *render.PLAN_FEATURES.values())
