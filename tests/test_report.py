"""Change-first report (#146): classes, fingerprints, Unexpected first, cohorts, full report, publishing.

Fixtures (tests/fixtures/report/):
- newhost-events.jsonl: a real plan, sanitized (hostnames mapped to class-style names, addresses to
  192.0.2.0/24, keys and domains replaced, long scripts elided to their line counts). A PR that adds a
  new DNS host (pi-01) and three roles for it; the fleet also picks up the new host's key
  (ssh_known_hosts, not a role the PR touched) and one build host has a no-diff change. The original
  comment was 59 KB, 1,523 lines, 38 collapsibles, and still left out 11 results.
- The fleet scenarios below are synthetic: one identical change on a class, a divergent host, a gap,
  drift outside the PR, a no-diff change, a failed host and an unclassified pet.

Golden files: set FERRY_UPDATE_GOLDEN=1 to rewrite them after a deliberate change, and read the diff.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from ferry import render, report
from ferry.results import parse_events, parse_file
from ferry.sanitize import Redactor
from ferry.scope import Scope
from test_engine import env  # noqa: F401 - the engine fixture

FIX = Path(__file__).parent / "fixtures" / "report"
SHA = "89a8601a" + "0" * 32
CLASSES = ["daq", "pi", "build"]
RED = Redactor([], [], ["*.key", "*.pem", "/etc/shadow*"])


def golden(name: str, text: str) -> None:
    path = FIX / name
    if os.environ.get("FERRY_UPDATE_GOLDEN") or not path.exists():
        path.write_text(text)
    assert text == path.read_text(), f"{name} changed; FERRY_UPDATE_GOLDEN=1 to accept"


# ---- the real plan, sanitized ----------------------------------------------------------------------


def newhost():
    run = parse_file(FIX / "newhost-events.jsonl", "FERRY_HOST_BUSY")
    roles = ("nebula_sync", "pihole_ftl", "pihole_install")
    reasons = [("docs/dns.md", "ignored"), ("lode/dns.md", "ignored"),
               ("inventories/lab/host_vars/pi-01.yml", "host pi-01"),
               ("inventories/lab/known_hosts", "not a known host/group/role file")]
    reasons += [(f"roles/{r}/tasks/main.yml", f"role {r} (play in site.yml targets all:!build_only)") for r in roles]
    reasons += [("site.yml", "top-level playbook")]
    sc = Scope(everything=True, reasons=reasons, roles=set(roles), hosts={"pi-01"})
    return run, sc


def plan_body(run, sc, rep, link="[ferry plan (lab)](https://example.invalid/runs/1)", budget=10000):
    meta = {"v": 1, "inventory": "lab", "sha": SHA, "clean": run.clean}
    return render.plan_comment("lab", SHA, sc, run, meta, RED, 60000, rep=rep, report_link=link, budget=budget)


def test_newhost_comment_is_small_and_complete():
    run, sc = newhost()
    rep = report.build(run, sc, CLASSES, RED)
    body = plan_body(run, sc, rep)
    golden("newhost-comment.md", body)
    assert len(body) < 10_000
    assert "omitted" not in body and "cut here" not in body and "not listed" not in body
    # Every distinct change has its line in the comment (zero omissions).
    for ch in rep.changes:
        assert report.inline(ch.task) in body, ch.task
    assert body.rstrip().splitlines()[-1].startswith("<!-- ferry:plan ")
    assert "📄 **Full report:** [ferry plan (lab)](https://example.invalid/runs/1)" in body


def test_newhost_unexpected_lists_the_fleet_side_effects():
    run, sc = newhost()
    rep = report.build(run, sc, CLASSES, RED)
    got = [(i.kind, i.change.role, i.change.task, sorted(i.hosts)) for i in rep.unexpected]
    assert got == [
        ("drift", "ssh_known_hosts", "Fleet host keys", ["daq-01", "daq-02", "daq-03", "pi-02", "pi-03", "pi-04"]),
        ("drift", "macos_base", "Pending base changes (check mode)", ["build-02"]),
    ]
    # The fleet-wide key change is one change with one diff for all six hosts.
    keys = next(c for c in rep.changes if c.role == "ssh_known_hosts")
    assert len(keys.variants) == 2  # the six peers, and the new host's own (expected) first write
    assert sorted(keys.variants[0].hosts) == ["daq-01", "daq-02", "daq-03", "pi-02", "pi-03", "pi-04"]
    assert rep.coverage(keys.variants[0].hosts) == "daq 3/3 · pi 3/4"
    assert rep.classes == {"build-01": "build", "build-02": "build", "daq-01": "daq", "daq-02": "daq",
                           "daq-03": "daq", "pi-01": "pi", "pi-02": "pi", "pi-03": "pi", "pi-04": "pi"}


def test_newhost_full_report_has_every_task_result():
    run, sc = newhost()
    rep = report.build(run, sc, CLASSES, RED)
    full = report.full(rep, "ferry plan: lab @ 89a8601a", RED, sc)
    golden("newhost-full.md", full)
    section = full.split("## Task results by host", 1)[1].split("## Scope", 1)[0]
    assert len(re.findall(r"^- ", section, re.M)) == len(run.changes) == 56
    for c in run.changes:
        assert report.inline(c.task) in section
    for cid in (c.id for c in rep.changes):
        assert f"({cid})" in full or f"### {cid} " in full
    # Scope keeps the ignored files out of "why" in the comment, but the full report lists them.
    assert "docs/dns.md" in full


def test_newhost_cheap_fixes():
    run, sc = newhost()
    rep = report.build(run, sc, CLASSES, RED)
    body = plan_body(run, sc, rep)
    full = report.full(rep, "t", RED, sc)
    # Real target paths instead of the controller's temp copy where ferry knows the target.
    assert "+++ /etc/ssh/sshd_config.d/10-ansible-hardening.conf" in full
    # Ignored files are counted, not listed, in "why".
    assert "docs/dns.md" not in body and "2 ignored file(s)" in body
    # A no-diff change still names its task.
    assert "Pending base changes" in body and "no diff reported by the module" in body


# ---- synthetic fleets ------------------------------------------------------------------------------

GROUPS = {**{f"compute-0{i}": ["compute"] for i in range(1, 7)},
          **{f"storage-0{i}": ["storage"] for i in range(1, 4)},
          "daq-01": ["daq"], "daq-02": ["daq"], "lab-pet": ["misc"]}
DROPIN = {"before": "", "after": "PermitRootLogin no\nPasswordAuthentication no\n", "after_header": "/x/.ansible/tmp/t.j2"}
DROPIN_07 = {"before": "", "after": "PermitRootLogin no\nPasswordAuthentication yes\n", "after_header": "/x/.ansible/tmp/t.j2"}
TARGET = "/etc/ssh/sshd_config.d/hardening.conf"


def ev(host, task, status="changed", role="sshd", diff=None, msg=None, target=None):
    e = {"type": "result", "host": host, "task": task, "role": role, "status": status,
         "changed": status == "changed", "diff": diff or [], "msg": msg, "no_log": False, "groups": ["all"] + GROUPS[host]}
    if target:
        e["target"] = target
    return json.dumps(e)


def fleet_events(full=True):
    lines = []
    hosts = sorted(GROUPS)
    for h in hosts:
        if h.startswith(("compute", "storage")) or h == "lab-pet" and full:
            lines.append(ev(h, "Hardening drop-in", diff=[DROPIN_07 if h == "storage-03" and full else DROPIN], target=TARGET))
        if full and h.startswith("compute") and h != "compute-06":
            lines.append(ev(h, "Reload ssh"))
        if full and h in ("compute-01", "compute-02", "compute-03"):
            lines.append(ev(h, "Refresh the apt cache", role="unattended_upgrades"))
    if full:
        lines.append(ev("daq-01", "Hardening drop-in", "failed", msg="Destination /etc/ssh not writable"))
        lines.append(ev("daq-02", "Hardening drop-in", "ok"))
    else:
        for h in ("daq-01", "daq-02", "lab-pet"):
            lines.append(ev(h, "Gathering Facts", "ok"))
    st = {}
    for line in lines:
        e = json.loads(line)
        s = st.setdefault(e["host"], {"ok": 3, "changed": 0, "failures": 0, "unreachable": 0, "skipped": 0})
        s["changed"] += e["status"] == "changed"
        s["failures"] += e["status"] == "failed"
    lines.append(json.dumps({"type": "stats", "hosts": st}))
    return parse_events(lines, "FERRY_HOST_BUSY", rc=2 if full else 0)


def sshd_scope():
    return Scope(patterns={"all"}, reasons=[("roles/sshd/templates/hardening.conf.j2", "role sshd -> all")],
                 roles={"sshd"})


def test_fleet_outliers_first():
    run = fleet_events()
    rep = report.build(run, sshd_scope(), ["compute", "storage", "daq"], RED)
    got = [(i.kind, i.change.task, sorted(i.hosts)) for i in rep.unexpected]
    assert got == [
        ("failed", "Hardening drop-in", ["daq-01"]),
        ("drift", "Refresh the apt cache", ["compute-01", "compute-02", "compute-03"]),
        ("divergent", "Hardening drop-in", ["storage-03"]),
        ("gap", "Reload ssh", ["compute-06"]),
    ]
    dropin = next(c for c in rep.changes if c.task == "Hardening drop-in" and c.status == "changed")
    assert rep.coverage(dropin.hosts) == "compute 6/6 · storage 3/3 · unclassified 1/1"
    assert sorted(dropin.variants[0].hosts) == sorted([f"compute-0{i}" for i in range(1, 7)]
                                                       + ["lab-pet", "storage-01", "storage-02"])
    assert rep.classes["lab-pet"] == "unclassified"
    div = next(i for i in rep.unexpected if i.kind == "divergent")
    assert div.detail == "storage, 2-line delta" and "+PasswordAuthentication yes" in div.text
    body = plan_body(run, sshd_scope(), rep)
    golden("fleet-comment.md", body)
    assert body.index("Unexpected") < body.index("As expected")
    assert "**❌ plan is not clean**" in body and "⚠️ 4 unexpected" in body
    # The diff of 9 identical hosts is rendered once.
    assert body.count("+PermitRootLogin no") == 2  # the shared variant, and the divergent delta's context
    assert "<b>failed:</b>" in body and "<b>not from this change:</b>" in body
    assert "<b>missing on class peers:</b>" in body and "<b>differs from its class peers:</b>" in body
    # The no-diff change still says what it is.
    assert "Refresh the apt cache" in body and "no diff reported by the module" in body
    # Cohorts: compute A (01-03: drop-in, reload, apt) / B (04-05) / C (06, no reload).
    assert "**Cohorts:** `compute` A=3 (3 changes) B=2 (2 changes) C=1 (1 change)" in body


def test_only_what_you_expected():
    run = fleet_events(full=False)
    rep = report.build(run, sshd_scope(), ["compute", "storage", "daq"], RED)
    assert rep.unexpected == []
    body = plan_body(run, sshd_scope(), rep)
    assert "✅ **Only what you expected:** `sshd` on compute 6/6 · storage 3/3." in body
    assert "#### ⚠️ Unexpected" not in body
    assert "**✅ plan is clean** · 9/12 hosts change · 1 distinct changes (9 task results)" in body


def test_ferry_expect_line_narrows_classes_and_replaces_roles():
    desc = "Hardening.\n\nferry-expect: classes=compute,storage roles=sshd,unattended_upgrades\n"
    explicit = report.parse_expect(desc)
    assert explicit == {"classes": {"compute", "storage"}, "roles": {"sshd", "unattended_upgrades"}}
    run = fleet_events()
    rep = report.build(run, sshd_scope(), ["compute", "storage", "daq"], RED, explicit)
    kinds = [(i.kind, i.change.task, sorted(i.hosts)) for i in rep.unexpected]
    assert ("outside", "Hardening drop-in", ["lab-pet"]) in kinds
    assert not any(k == "drift" for k, _, _ in kinds)  # apt refresh is expected now
    body = plan_body(run, sshd_scope(), rep)
    assert "**Expected** (from `ferry-expect:`)" in body and "<b>outside the expected classes:</b>" in body


def test_ferry_expect_ignores_junk():
    assert report.parse_expect("no line here") is None
    assert report.parse_expect("ferry-expect: roles=<img>,ok colour=red") == {"roles": {"ok"}}


def test_classes_fall_back_to_the_smallest_group():
    run = fleet_events(full=False)
    assert report.classify(run, [])["compute-01"] == "compute"
    assert report.classify(run, ["nope"])["compute-01"] == "unclassified"


def test_host_names_are_masked_only_to_merge_host_specific_diffs():
    lines = [json.dumps({"type": "result", "host": h, "task": f"Write {h}.json", "role": "agent", "status": "changed",
                         "diff": [{"before": "", "after": f'{{"name": "{h}"}}\n', "after_header": f"/etc/{h}.json"}],
                         "groups": ["all", "compute"]}) for h in ("compute-01", "compute-02")]
    run = parse_events(lines + [json.dumps({"type": "stats", "hosts": {}})], "B")
    rep = report.build(run, None, ["compute"], RED)
    (ch,) = rep.changes
    assert ch.task == f"Write {report.HOST_MASK}.json" and len(ch.variants) == 1
    assert report.HOST_MASK in ch.variants[0].text


def test_untrusted_names_are_escaped_in_summaries():
    lines = [json.dumps({"type": "result", "host": "h1", "task": "<img src=x onerror=alert(1)>", "role": "r`<b>",
                         "status": "changed", "diff": [], "groups": ["all", "<script>"]}),
             json.dumps({"type": "stats", "hosts": {"h1": {"changed": 1}}})]
    run = parse_events(lines, "B")
    rep = report.build(run, None, [], RED)
    body = plan_body(run, Scope(), rep)
    assert "<img" not in body and "<script>" not in body and "r`<b>" not in body


# ---- publishing --------------------------------------------------------------------------------------


def test_github_publishes_a_check_run():
    from ferry.vcs.github import GitHubBackend, GitHubClient
    calls = []

    def transport(method, url, headers, body):
        calls.append((method, url, json.loads(body) if body else None))
        return 201, json.dumps({"id": 7, "html_url": "https://github.com/o/r/runs/7"}).encode()

    gh = GitHubBackend(GitHubClient("t", transport=transport), "o/r")
    run, sc = newhost()
    rep = report.build(run, sc, CLASSES, RED)
    url = gh.publish_report(3, SHA, "ferry plan (lab)", "✅ plan is clean",
                            lambda plain: report.full(rep, "ferry plan: lab", RED, sc, plain=plain))
    assert url == "https://github.com/o/r/runs/7"
    method, where, data = calls[-1]
    assert method == "POST" and where.endswith("/repos/o/r/check-runs")
    assert data["head_sha"] == SHA and data["conclusion"] == "neutral" and data["status"] == "completed"
    out = data["output"]
    assert out["title"] == "✅ plan is clean"
    # The report is ~80 KB: it continues from summary into text, each under GitHub's 65,535.
    assert len(out["summary"]) <= 65535 and len(out.get("text", "")) <= 65535
    whole = out["summary"] + "\n" + out.get("text", "")
    assert "## Task results by host" in whole and "cut" not in out.get("text", "")[-200:]


def test_gitlab_publishes_an_upload():
    from ferry.vcs.gitlab import GitLabBackend, GitLabClient
    calls = []

    def transport(method, url, headers, body):
        calls.append((method, url, headers, body))
        return 201, json.dumps({"url": "/uploads/abc123/ferry-plan-lab-89a8601a.md",
                                "markdown": "[x](/uploads/abc123/ferry-plan-lab-89a8601a.md)"}).encode()

    gl = GitLabBackend(GitLabClient("https://gitlab.example/api/v4", "t", transport=transport), 5)
    url = gl.publish_report(3, SHA, "ferry plan (lab)", "✅ plan is clean", lambda plain: "PLAIN" if plain else "MD")
    assert url == "/uploads/abc123/ferry-plan-lab-89a8601a.md"
    method, where, headers, body = calls[-1]
    assert method == "POST" and where == "https://gitlab.example/api/v4/projects/5/uploads"
    assert headers["Content-Type"].startswith("multipart/form-data; boundary=ferry-")
    assert b'name="file"; filename="ferry-plan-lab-89a8601a.md"' in body and b"PLAIN" in body


class PublishingVCS:
    """FakeVCS plus publish_report."""

    def __init__(self, vcs, fail=False):
        self._vcs, self.fail, self.published = vcs, fail, []

    def __getattr__(self, name):
        return getattr(self._vcs, name)

    def publish_report(self, cr_id, sha, name, title, text):
        if self.fail:
            err = RuntimeError("nope")
            err.status = 403
            raise err
        self.published.append((cr_id, sha, name, title, text(False)))
        return "https://example.invalid/checks/9"


@pytest.mark.parametrize("fail", [False, True])
def test_engine_links_the_full_report_or_keeps_details_in_the_comment(env, fail):
    from fakes import ev_stats, stats
    cfg, vcs, locks, clock, make = env
    vcs.add_cr(1, "c0ffee" + "0" * 34, files=["inventories/homelab/host_vars/dns-1.yml"],
               description="ferry-expect: roles=base")
    eng, runner = make(([json.dumps({"type": "result", "host": "dns-1", "task": "Set motd", "role": "base",
                                     "status": "changed", "groups": ["all", "dns"],
                                     "diff": [{"before": "a\n", "after": "b\n", "before_header": "/etc/motd"}]}),
                         ev_stats(**{"dns-1": stats(changed=1)})], 0))
    pub = PublishingVCS(vcs, fail=fail)
    eng.vcs = pub
    out = eng.plan(1, "c0ffee" + "0" * 34, "pip")
    assert out.ok
    body = vcs.notes[1][-1].body
    if fail:
        assert "_not published (403); details are in this comment_" in body
    else:
        assert "[ferry plan (homelab)](https://example.invalid/checks/9)" in body
        (_, sha, name, title, text), = pub.published
        assert name == "ferry plan (homelab)" and title.startswith("✅ plan is clean")
        assert "Set motd" in text and "## Task results by host" in text
    assert "**Expected** (from `ferry-expect:`): roles `base`" in body


def test_the_role_prefix_ansible_puts_on_task_names_is_dropped():
    lines = [json.dumps({"type": "result", "host": "h1", "task": "sshd : Hardening drop-in", "role": "sshd",
                         "status": "changed", "diff": [], "groups": ["all"]}),
             json.dumps({"type": "stats", "hosts": {"h1": {"changed": 1}}})]
    run = parse_events(lines, "B")
    rep = report.build(run, None, [], RED)
    assert rep.changes[0].task == "Hardening drop-in" and rep.changes[0].label == "sshd: Hardening drop-in"
    full = report.full(rep, "t", RED)
    assert "changed: Hardening drop-in (sshd)" in full
