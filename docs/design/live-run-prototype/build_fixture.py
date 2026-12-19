#!/usr/bin/env python3
"""Build the replay fixture for the live run view prototype and embed it in index.html.

    python3 docs/design/live-run-prototype/build_fixture.py

What is recorded and what is not:

- The task names, roles, hosts, classes, diffs and per-host totals of the `apply` / `apply-clean` /
  `plan` scenarios come from tests/fixtures/report/newhost-events.jsonl, the sanitized recording of
  a real 9-host run that the report and audit tests already use.
- That recording predates task-start events and its timestamps are placeholders, so the timing here
  is modelled: seeded, with package installs slow and file edits fast, and a total that matches what
  an all-hosts run of a fleet this size takes (about 11 minutes).
- The failure on daq-02, the deferral of pi-03 and the slow answer from pi-04 are injected so the
  page has those states to show. The `apply-clean` scenario is the same run without them.
- The `fleet` scenario (200 hosts) is synthetic. No public recording of a run that size exists. It
  reuses recorded task names and diffs.

The output is deterministic: running this twice gives the same bytes.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import random
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SOURCE = ROOT / "tests/fixtures/report/newhost-events.jsonl"
PAGE = HERE / "index.html"
MARK_A = "<script id=fixture type=application/json>"
MARK_B = "</script><!-- /fixture -->"

LINUX_ONLY = {"pihole_install", "nebula_sync", "pihole_ftl"}  # roles that target one host here
SLOW = re.compile(r"package|Pinned installer|Install the wanted helpers", re.I)
QUICK = re.compile(r"Reload|Restart|Timer|directory|Units", re.I)


def unified(entry: dict, target: str | None) -> str:
    if "prepared" in entry:
        return str(entry["prepared"]).rstrip("\n")
    name = entry.get("after_header") or entry.get("before_header") or target or "(content)"
    if ".ansible/tmp" in name:
        name = target or "(content)"
    before = str(entry.get("before") or "").splitlines()
    after = str(entry.get("after") or "").splitlines()
    return "\n".join(difflib.unified_diff(before, after, name, name, lineterm=""))


def load():
    events = [json.loads(line) for line in SOURCE.read_text().splitlines() if line.strip()]
    results = [e for e in events if e["type"] == "result"]
    stats = next(e for e in events if e["type"] == "stats")["hosts"]
    groups: dict[str, str] = {}
    classes = ("build", "daq", "pi")  # as `classes:` in ferry.yaml: the first match wins
    for e in results:
        hit = next((c for c in classes if c in (e.get("groups") or [])), None)
        if hit:
            groups.setdefault(e["host"], hit)
    for host in stats:
        groups.setdefault(host, host.split("-")[0])
    return results, stats, groups


def build_changes(results):
    """One entry per distinct (role, task): the change fingerprint, with its diff rendered once."""
    changes: dict[str, dict] = {}
    order: list[tuple[str, str]] = []
    by_key: dict[tuple[str, str], str] = {}
    for e in results:
        key = (e["role"], e["task"])
        if key in by_key:
            continue
        cid = f"C{len(by_key) + 1}"
        by_key[key] = cid
        order.append(key)
        diff = "\n".join(filter(None, (unified(d, e.get("target")) for d in e.get("diff") or [])))
        changes[cid] = {
            "role": e["role"],
            "task": e["task"],
            "target": e.get("target"),
            "diff": diff or None,
            "unexpected": "not from this change" if e["role"] in ("ssh_known_hosts", "macos_base") else None,
        }
    return changes, order, by_key


def duration(rng: random.Random, name: str) -> float:
    if SLOW.search(name):
        return rng.uniform(24, 46)
    if QUICK.search(name):
        return rng.uniform(3, 7)
    return rng.uniform(6, 15)


def pets(results, stats, groups, changes, order, by_key, *, action, inject, seed):
    rng = random.Random(seed)
    hosts = sorted(stats)
    recorded: dict[tuple[str, str], dict[str, str]] = {}
    for e in results:
        recorded.setdefault((e["role"], e["task"]), {})[e["host"]] = e["status"]
    # run order: as recorded, with the macOS task right after the fleet-wide known_hosts task
    tasks = [k for k in order if k[0] != "macos_base"]
    at = next(i for i, k in enumerate(tasks) if k[0] == "ssh_known_hosts")
    tasks[at + 1:at + 1] = [k for k in order if k[0] == "macos_base"]

    deferred = {"pi-03"} if inject else set()
    failed_host, failed_task = ("daq-02", "Unattended-upgrades package") if inject else (None, None)
    slow_host, slow_task = ("pi-04", "Node exporter packages") if inject else (None, None)

    ev: list[dict] = []
    t = 0.0
    ev.append({"t": t, "e": "state", "s": "queued", "why": "1 run ahead on this inventory's lock"})
    t += 9
    ev.append({"t": t, "e": "state", "s": "preparing", "why": "checking out the commit, installing collections"})
    t += 13
    ev.append({"t": t, "e": "state", "s": "running"})
    for h in sorted(deferred):
        ev.append({"t": t, "e": "defer", "h": h, "reason": "busy: a job is in progress", "until": 4800})

    alive = [h for h in hosts if h not in deferred]
    seen = {h: 0 for h in hosts}
    scale = 0.8 if action == "plan" else 1.0
    last_task_of = {}
    for i, key in enumerate(tasks):
        role = key[0]
        if role == "macos_base":
            last_task_of.update({h: i for h in alive if groups[h] == "build"})
        elif role in LINUX_ONLY:
            last_task_of["pi-01"] = i
        else:
            last_task_of.update({h: i for h in alive if groups[h] != "build"})

    for i, key in enumerate(tasks):
        role, name = key
        if role == "macos_base":
            targets = [h for h in alive if groups[h] == "build"]
        elif role in LINUX_ONLY:
            targets = ["pi-01"]
        else:
            targets = [h for h in alive if groups[h] != "build"]
        if not targets:
            continue
        d = duration(rng, name) * scale
        ev.append({"t": round(t, 1), "e": "task", "i": i + 1, "n": len(tasks), "role": role,
                   "name": name, "hosts": len(targets)})
        answers = sorted((rng.uniform(0.35, 1.0) * d, h) for h in targets)
        slow_extra = 0.0
        if name == slow_task and slow_host in targets:
            slow_extra = 74.0
            answers = sorted((a, h) for a, h in answers if h != slow_host) + [(d + slow_extra, slow_host)]
            ev.append({"t": round(t + d + 12, 1), "e": "wait", "hosts": [slow_host],
                       "since": round(t, 1), "peers": round(d * 0.7)})
        count = 0
        for a, h in answers:
            count += 1
            at_t = round(t + a, 1)
            status = recorded.get(key, {}).get(h)
            if name == failed_task and h == failed_host:
                ev.append({"t": at_t, "e": "res", "h": h, "c": by_key[key], "s": "failed",
                           "msg": "Failed to lock apt for exclusive operation: "
                                  "/var/lib/dpkg/lock-frontend is held by process 2214 (unattended-upgr)"})
                ev.append({"t": at_t, "e": "ans", "i": i + 1, "c": count})
                continue
            if status == "changed":
                ev.append({"t": at_t, "e": "res", "h": h, "c": by_key[key], "s": "changed"})
            seen[h] += 1
            total = stats[h]["ok"] + stats[h]["skipped"]
            done = last_task_of.get(h) == i
            # ok/skipped are counted, never listed: they advance toward the recorded totals
            share = 1.0 if done else min(0.97, (i + 1) / (last_task_of.get(h, len(tasks)) + 1))
            ok = round(stats[h]["ok"] * share)
            sk = round(stats[h]["skipped"] * share)
            ev.append({"t": at_t, "e": "ok", "h": h, "ok": ok, "sk": sk, "of": total})
            ev.append({"t": at_t, "e": "ans", "i": i + 1, "c": count})
            if done:
                ev.append({"t": at_t, "e": "hdone", "h": h})
        if name == failed_task and failed_host in alive:
            alive = [h for h in alive if h != failed_host]
        t += d + slow_extra + rng.uniform(0.3, 1.2)

    ev.sort(key=lambda e: e["t"])
    t = round(t + 2, 1)
    if action == "plan":
        ev.append({"t": t, "e": "end", "verdict": "plan is clean", "rc": 0})
        ev.append({"t": t, "e": "gate", "s": "waiting_approval", "have": 0, "need": 1,
                   "hint": "/ferry apply lab"})
    elif inject:
        ev.append({"t": t, "e": "end", "verdict": "apply failed", "rc": 2})
        ev.append({"t": t + 120, "e": "catchup", "h": "pi-03", "outcome": "still deferred",
                   "note": "busy: a job is in progress · next check in 15 min"})
        ev.append({"t": t + 1020, "e": "catchup", "h": "pi-03", "outcome": "caught up",
                   "note": "applied 89a8601a · 1 change", "run": "01KCRB7M2A0000000000000000"})
    else:
        ev.append({"t": t, "e": "end", "verdict": "applied", "rc": 0})
    return ev


def fleet(changes, by_key, seed):
    rng = random.Random(seed)
    hosts = ([(f"compute-{i:03d}", "compute") for i in range(1, 121)]
             + [(f"storage-{i:02d}", "storage") for i in range(1, 49)]
             + [(f"daq-{i:02d}", "daq") for i in range(1, 25)]
             + [(n, "unclassified") for n in ("backup-01", "bastion-01", "console-01", "gateway-01",
                                               "gateway-02", "monitor-01", "relay-01", "relay-02")])
    cls = dict(hosts)
    c = lambda role, task: by_key[(role, task)]  # noqa: E731
    base = changes[c("sshd", "Hardening drop-in")]
    changes["C1b"] = {
        "role": base["role"], "task": base["task"], "target": base["target"], "unexpected": "differs from its class",
        "differs_from": "C1",
        "diff": base["diff"].replace("+MaxAuthTries 3", "+MaxAuthTries 6"),
    }
    every = lambda h: True  # noqa: E731
    plan = [
        ("sshd", "Hardening drop-in", every, "C"),
        ("ssh_user_ca", "CA public key", every, None),
        ("ssh_user_ca", "CA drop-in", every, None),
        ("chrony", "Chrony config", lambda h: cls[h] == "daq", "C"),
        ("unattended_upgrades", "Unattended-upgrades package", lambda h: cls[h] == "compute", None),
        ("unattended_upgrades", "Periodic settings", lambda h: cls[h] == "compute", "C"),
        ("node_exporter", "Host checks script", every, None),
        ("node_exporter", "Host checks units", every, None),
        ("syslog_forward", "Forward config", lambda h: cls[h] == "storage", "C"),
        ("ssh_host_cert", "Units of ssh-host-cert-renew", every, None),
        ("ssh_known_hosts", "Fleet host keys", every, "U"),
        ("sshd", "Reload ssh service", every, "C"),
        ("chrony", "Restart chrony", lambda h: cls[h] == "daq", "C"),
        ("syslog_forward", "Restart rsyslog", lambda h: cls[h] == "storage", "C"),
        ("access_guard", "Access is intact", every, None),
    ]
    deferred = {"daq-05", "daq-11"}
    already = set(rng.sample([h for h, k in hosts if k == "compute"], 7))  # already have the periodic settings
    drift = {"compute-012", "compute-047", "storage-31", "gateway-02"}  # known_hosts drift
    ev = [{"t": 0, "e": "state", "s": "queued", "why": "waiting for an executor"},
          {"t": 4, "e": "state", "s": "preparing", "why": "checking out the commit, installing collections"},
          {"t": 21, "e": "state", "s": "running"}]
    for h in sorted(deferred):
        ev.append({"t": 21, "e": "defer", "h": h, "reason": "busy: acquisition running", "until": 3000})
    t = 21.0
    alive = [h for h, _ in hosts if h not in deferred]
    for i, (role, name, pick, kind) in enumerate(plan):
        targets = [h for h in alive if pick(h)]
        d = (rng.uniform(40, 60) if "package" in name else rng.uniform(14, 30)) * (0.5 + len(targets) / 300)
        ev.append({"t": round(t, 1), "e": "task", "i": i + 1, "n": len(plan), "role": role, "name": name,
                   "hosts": len(targets)})
        answers = sorted((rng.betavariate(2, 2.5) * d, h) for h in targets)
        extra = 0.0
        if name == "Forward config":
            extra = 66.0
            answers = sorted((a, h) for a, h in answers if h != "storage-19") + [(d + extra, "storage-19")]
            ev.append({"t": round(t + d + 15, 1), "e": "wait", "hosts": ["storage-19"], "since": round(t, 1),
                       "peers": round(d * 0.6)})
        gone = []
        count = 0
        last_tick = -9.0
        for a, h in answers:
            count += 1
            at_t = round(t + a, 1)
            if i == 0 and h == "compute-031":
                ev.append({"t": at_t, "e": "res", "h": h, "c": c(role, name), "s": "unreachable",
                           "msg": "Failed to connect to the host via ssh: connect to host compute-031 port 22: "
                                  "Connection timed out"})
                gone.append(h)
            elif name == "Unattended-upgrades package" and h == "compute-088":
                ev.append({"t": at_t, "e": "res", "h": h, "c": c(role, name), "s": "failed",
                           "msg": "Failed to lock apt for exclusive operation: /var/lib/dpkg/lock-frontend "
                                  "is held by process 2214 (unattended-upgr)"})
                gone.append(h)
            elif kind == "C" and not (name == "Periodic settings" and h in already):
                cid = "C1b" if (name == "Hardening drop-in" and h == "storage-07") else c(role, name)
                ev.append({"t": at_t, "e": "res", "h": h, "c": cid, "s": "changed"})
            elif kind == "U" and h in drift:
                ev.append({"t": at_t, "e": "res", "h": h, "c": c(role, name), "s": "changed"})
            if at_t - last_tick >= 0.9 or count == len(answers):
                ev.append({"t": at_t, "e": "ans", "i": i + 1, "c": count})
                last_tick = at_t
        alive = [h for h in alive if h not in gone]
        t += d + extra + rng.uniform(0.5, 1.5)
    ev.sort(key=lambda e: e["t"])
    t = round(t + 3, 1)
    for h in alive:
        ev.append({"t": t, "e": "hdone", "h": h})
    ev.append({"t": t, "e": "end", "verdict": "apply failed", "rc": 2})
    return [{"name": h, "cls": k} for h, k in hosts], ev


def seal(scenario: dict) -> None:
    """The hash the page shows at the end is the sha256 of the events it replayed."""
    run = [e for e in scenario["events"] if e["e"] != "catchup"]
    canon = json.dumps(run, sort_keys=True, separators=(",", ":")).encode()
    for e in scenario["events"]:
        if e["e"] == "end":
            e["sha256"] = hashlib.sha256(canon).hexdigest()


def main() -> None:
    results, stats, groups = load()
    changes, order, by_key = build_changes(results)
    pet_hosts = [{"name": h, "cls": groups[h]} for h in sorted(stats)]
    run = {"repo": "example/ansible", "change": "#101",
           "change_url": "https://code.example.invalid/example/ansible/-/merge_requests/101",
           "commit": "89a8601a00000000000000000000000000000000", "inventory": "lab", "limit": "none",
           "tags": "all", "by": "alice", "when": "2026-12-16 21:53:20 UTC", "ferry": "0.17.0-design",
           "trace": "00000000000000000000000000000001"}
    common = dict(pets=(results, stats, groups, changes, order, by_key))
    sc = {}
    sc["apply"] = {
        "label": "Apply, 9 hosts: one failure, one deferred", "hosts": pet_hosts,
        "run": {**run, "id": "01KCRB6V1E0000000000000000", "action": "apply"},
        "history": [612, 655, 688, 701, 742], "scope": "all hosts",
        "events": pets(*common["pets"], action="apply", inject=True, seed=156),
    }
    sc["apply-clean"] = {
        "label": "Apply, 9 hosts: clean", "hosts": pet_hosts,
        "run": {**run, "id": "01KCRB6V1F0000000000000000", "action": "apply"},
        "history": [612, 655, 688, 701, 742], "scope": "all hosts",
        "events": pets(*common["pets"], action="apply", inject=False, seed=156),
    }
    sc["plan"] = {
        "label": "Plan, 9 hosts, then waiting for approval", "hosts": pet_hosts,
        "run": {**run, "id": "01KCRB5Q7E0000000000000000", "action": "plan"},
        "history": [498, 512, 547, 560, 590], "scope": "all hosts",
        "events": pets(*common["pets"], action="plan", inject=False, seed=146),
    }
    fleet_hosts, fleet_events = fleet(changes, by_key, seed=200)
    sc["fleet"] = {
        "label": "Apply, 200 hosts in 3 classes (synthetic)", "hosts": fleet_hosts,
        "run": {**run, "id": "01KCRB9C4K0000000000000000", "action": "apply", "inventory": "fleet",
                "change": "#118", "change_url": run["change_url"].replace("101", "118"),
                "commit": "4c1d09e200000000000000000000000000000000"},
        "history": [], "scope": "all hosts", "events": fleet_events,
    }
    sc["refused"] = {
        "label": "Refused before anything ran", "hosts": pet_hosts,
        "run": {**run, "id": "01KCRB6V1G0000000000000000", "action": "apply"},
        "history": [612, 655, 688, 701, 742], "scope": "all hosts",
        "events": [
            {"t": 0, "e": "state", "s": "queued", "why": "1 run ahead on this inventory's lock"},
            {"t": 6, "e": "state", "s": "refused",
             "why": "The plan is stale: commit 89a8601a was planned, the change is now at 5e0b77c1.",
             "fix": "Comment /ferry plan lab, review the new plan, then apply."},
        ],
    }
    sc["superseded"] = {
        "label": "Superseded while queued", "hosts": pet_hosts,
        "run": {**run, "id": "01KCRB5Q7D0000000000000000", "action": "plan"},
        "history": [498, 512, 547, 560, 590], "scope": "all hosts",
        "events": [
            {"t": 0, "e": "state", "s": "queued", "why": "1 run ahead on this inventory's lock"},
            {"t": 11, "e": "state", "s": "superseded",
             "why": "A newer commit (5e0b77c1) was pushed before this plan started.",
             "by": "01KCRB5Q7E0000000000000000"},
        ],
    }
    for s in sc.values():
        seal(s)
    fixture = {
        "meta": {"source": "tests/fixtures/report/newhost-events.jsonl",
                 "note": "content recorded; timing modelled; failure, deferral and slow host injected; "
                         "fleet scenario synthetic. See build_fixture.py."},
        "changes": changes, "scenarios": sc,
    }
    blob = json.dumps(fixture, sort_keys=True, separators=(",", ":")).replace("</", "<\\/")
    page = PAGE.read_text()
    a = page.index(MARK_A) + len(MARK_A)
    b = page.index(MARK_B)
    PAGE.write_text(page[:a] + blob + page[b:])
    for name, s in sc.items():
        print(f"{name:12s} {len(s['events']):5d} events, ends at {s['events'][-1]['t']:.0f} s")
    print(f"fixture {len(blob) / 1024:.0f} KB embedded in {PAGE.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
