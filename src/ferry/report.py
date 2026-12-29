"""Change-first plan/apply report (#146).

The reviewer's first question is "what does this change do to the fleet, and is that only what I
expected?". So the report is built around changes, not hosts:

- A *change* is one task (role + task name) with one outcome. Hosts that get the same diff share a
  *variant* (a fingerprint of the normalized diff: temp paths replaced by the real target, the host's
  own name masked), and each variant's diff is shown once.
- Hosts map to *classes* (`report.classes`: inventory groups, first match wins, else `unclassified`),
  and every change shows its coverage per class (`compute 40/40`).
- *Expected* comes from the change request: the roles, hosts and groups its files touch (scope.py),
  or a `ferry-expect:` line in its description, which replaces what ferry derives.
- *Unexpected* is listed first, worst first: failed/unreachable/blocked hosts, changes outside the
  expected classes, changes from roles the PR didn't touch (drift, side effects), hosts whose diff
  differs from their class peers, and hosts that miss a change their class peers get. When nothing is
  unexpected the verdict says so in one line.
- *Cohorts*: hosts of a class with identical plans.

The comment carries the verdict, the unexpected items and the deduplicated changes within a size
budget; the full report (every task result of every host) is published next to it by the code host
backend (GitHub check run, GitLab upload) and linked. Everything host- or PR-derived goes through the
Redactor and is escaped, as in render.py.
"""

from __future__ import annotations

import difflib
import hashlib
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .results import RunResult, TaskChange, diff_paths, render_diff
from .sanitize import MASK, Redactor
from .scope import Scope

UNCLASSIFIED = "unclassified"
HOST_MASK = "⟨host⟩"  # ⟨host⟩: where a diff had the host's own name
_SKIP_GROUPS = {"all", "ungrouped"}
_NAME = re.compile(r"\A[A-Za-z0-9_.-]{1,100}\Z")
_EXPECT_RE = re.compile(r"^[ \t>*-]*ferry-expect:[ \t]*(?P<body>[^\r\n]*)$", re.MULTILINE | re.IGNORECASE)
# Diffs longer than this stay out of the comment (they're in the full report).
COMMENT_DIFF_LINES = 40

ICON = {"changed": "🟡", "failed": "❌", "unreachable": "📵", "blocked": "⏸️", "deferred": "⏳", "ok": "✅"}
KIND_ICON = {"failed": "❌", "unreachable": "📵", "blocked": "⏸️", "outside": "🎯", "drift": "🔀",
             "divergent": "≠", "gap": "∅"}
KIND_LABEL = {"failed": "failed", "unreachable": "unreachable", "blocked": "blocked",
              "outside": "outside the expected classes", "drift": "not from this change",
              "divergent": "differs from its class peers", "gap": "missing on class peers"}
_RANK = {"failed": 0, "unreachable": 0, "blocked": 0, "outside": 1, "drift": 2, "divergent": 3, "gap": 4}


# ---- escaping ------------------------------------------------------------------------------------

_INLINE_ESCAPES = {c: f"&#{ord(c)};" for c in "&<>`*_[]()~#|\\!@:"}


def inline(text) -> str:
    """Untrusted text outside code fences, rendered literally on one line (same as render.inline)."""
    s = " ".join(str(text or "").split())
    return "".join(_INLINE_ESCAPES.get(c, c) for c in s)


_CODE_SAFE = re.compile(r"\A[A-Za-z0-9_.,:/=+@ -]{1,120}\Z")


def code(text) -> str:
    """Untrusted text as a code span when it is plain (letters, digits, `_.,:/=+@ -`), else escaped.
    Plain text is harmless in HTML contexts (<summary>) too, so this is safe in both."""
    s = " ".join(str(text or "").split())
    if _CODE_SAFE.match(s) and "@" not in s:
        return f"`{s}`"
    return inline(s)


_PLAIN_NAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")


def name(text) -> str:
    """A group/class/host name: as is when it is a plain identifier, else escaped."""
    s = str(text or "")
    return s if _PLAIN_NAME.match(s) else inline(s)


def neutralize(text: str) -> str:
    return text.replace("<!--", "<!​--").replace("-->", "--​>")


def fence(text: str, lang: str = "") -> str:
    text = neutralize(text)
    ticks = "```"
    while ticks in text:
        ticks += "`"
    return f"{ticks}{lang}\n{text.rstrip()}\n{ticks}"


# ---- expectations --------------------------------------------------------------------------------


@dataclass
class Expectation:
    roles: set[str] = field(default_factory=set)
    hosts: set[str] = field(default_factory=set)
    groups: set[str] = field(default_factory=set)
    classes: set[str] = field(default_factory=set)  # empty: any class
    source: str = "derived"  # derived | ferry-expect
    unattributed: list[str] = field(default_factory=list)  # changed files ferry can't tie to a role/host

    @property
    def everything(self) -> bool:
        return "all" in self.groups

    def matches(self, role: str | None, host: str, groups: list[str]) -> bool:
        return bool((role and role in self.roles) or host in self.hosts or self.everything
                    or (set(groups) & self.groups))

    def describe(self, limit: int = 8) -> str:
        parts = []
        for label, names in (("roles", self.roles), ("hosts", self.hosts), ("groups", self.groups),
                             ("classes", self.classes)):
            if names:
                shown = ", ".join(code(n) for n in sorted(names)[:limit])
                more = f" +{len(names) - limit} more" if len(names) > limit else ""
                parts.append(f"{label} {shown}{more}")
        return "; ".join(parts) or "nothing"


def expect_dict(exp: Expectation) -> dict:
    """An Expectation as plain sorted lists (JSON), for a later catch-up (#158)."""
    return {k: sorted(getattr(exp, k)) for k in ("roles", "hosts", "groups", "classes") if getattr(exp, k)}


def parse_expect(description: str | None) -> dict | None:
    """The first `ferry-expect: classes=a,b roles=c hosts=d groups=e` line of a PR description, or
    None. Unknown keys and names that aren't plain identifiers are ignored."""
    m = _EXPECT_RE.search(description or "")
    if not m:
        return None
    out: dict[str, set[str]] = {}
    for part in m.group("body").replace("`", " ").split():
        key, sep, value = part.partition("=")
        key = key.strip().lower()
        if not sep or key not in ("classes", "roles", "hosts", "groups"):
            continue
        names = {v for v in value.split(",") if _NAME.match(v)}
        out.setdefault(key, set()).update(names)
    return out or None


def expectation(scope: Scope | None, explicit: dict | None = None) -> Expectation:
    """What the change is expected to change: derived from its files, or the PR's `ferry-expect:`
    line, which replaces the derived roles/hosts/groups for each key it names and adds classes."""
    exp = Expectation()
    if scope is not None:
        exp.roles, exp.hosts, exp.groups = set(scope.roles), set(scope.hosts), set(scope.groups)
        exp.unattributed = [f for f, why in scope.reasons
                            if why in ("not a known host/group/role file", "top-level playbook")
                            or why.startswith("playbook")]
    if explicit:
        exp.source = "ferry-expect"
        for key in ("roles", "hosts", "groups", "classes"):
            if key in explicit:
                setattr(exp, key, set(explicit[key]))
    return exp


# ---- the model -----------------------------------------------------------------------------------


@dataclass
class Variant:
    fp: str
    text: str  # rendered (redacted, host name masked) diff or message; "" = no diff reported
    hosts: list[str] = field(default_factory=list)
    note: str = ""  # e.g. "no_log task: changed, details hidden."
    more: str = ""  # without a diff: what the task was asked to do (markdown)

    @property
    def lines(self) -> int:
        return len(self.text.splitlines())


@dataclass
class Change:
    id: str
    status: str  # changed | failed | unreachable | blocked
    role: str | None
    task: str  # host name masked
    variants: list[Variant] = field(default_factory=list)
    expected: bool = True

    @property
    def hosts(self) -> list[str]:
        return sorted(h for v in self.variants for h in v.hosts)

    @property
    def label(self) -> str:
        return f"{self.role}: {self.task}" if self.role else self.task


@dataclass
class Item:
    kind: str
    change: Change
    hosts: list[str]
    detail: str = ""  # one line, ferry's own words (escaped already)
    text: str = ""  # drill-down diff/message (host-derived: fenced)
    note: str = ""  # ferry's own words when there is no text (markdown-safe)
    more: str = ""  # below the note, see Variant.more


@dataclass
class Report:
    run: RunResult
    classes: dict[str, str]  # host -> class
    members: dict[str, list[str]]  # class -> planned hosts
    changes: list[Change]
    items: list[Item]
    cohorts: dict[str, list[list[str]]]  # class -> host lists, biggest first
    expect: Expectation
    by_host: dict[str, list[tuple[str, TaskChange]]]  # host -> (change id, result), in run order

    @property
    def unexpected(self) -> list[Item]:
        return self.items

    def coverage(self, hosts: list[str]) -> str:
        per: dict[str, int] = {}
        for h in hosts:
            per[self.classes.get(h, UNCLASSIFIED)] = per.get(self.classes.get(h, UNCLASSIFIED), 0) + 1
        return " · ".join(f"{name(c)} {n}/{len(self.members.get(c, []))}" for c, n in sorted(per.items()))


def _mask_host(text: str, host: str) -> str:
    names = {host}
    if "." in host:
        names.add(host.split(".", 1)[0])
    for name in sorted(names, key=len, reverse=True):
        if len(name) < 3:
            continue
        text = re.sub(rf"(?<![A-Za-z0-9-]){re.escape(name)}(?![A-Za-z0-9-])", HOST_MASK, text)
    return text


def _diff_text(c: TaskChange, red: Redactor) -> tuple[str, str]:
    """(text, note) for one task result."""
    if c.status == "changed":
        if c.no_log:
            return "", "no_log task: changed, details hidden."
        parts = []
        for d in c.diffs:
            paths = diff_paths(d) + ([c.target] if c.target else [])
            if any(red.sensitive_path(p) for p in paths):
                shown = ", ".join(dict.fromkeys(p for p in paths if "/.ansible/tmp/" not in p))
                parts.append(f"{shown}: {MASK} (sensitive path, diff hidden)")
                continue
            text = render_diff(d, c.target)
            if text:
                parts.append(red.text(text))
        if not parts:
            where = f" ({code(red.text(c.target))})" if c.target else ""
            return "", f"changed; no diff from this module{where}"
        return "\n".join(parts), ""
    if c.status == "blocked":
        return red.text(c.msg or ""), "host refused changes"
    if c.no_log:
        return "", f"{c.status}, details hidden (no_log)"
    return red.text(str(c.msg or "")), c.status


def _more(changes: list[TaskChange], red: Redactor) -> str:
    """What stands in for a missing diff: what the task was asked to do. Not part of the fingerprint. The module's
    own message isn't shown: it can hold any value, and the audit page has it."""
    single = len(changes) == 1
    asked = Counter("\n".join(red.text(a) if single else _mask_host(red.text(a), c.host) for a in c.asked)
                    for c in changes if not c.no_log)
    lines = [a for a in asked if a]
    if not lines:
        return ""
    first = min(lines, key=lambda a: (-asked[a], a))
    out = [f"- {code(line)}" for line in first.split("\n")]
    if len(asked) > 1:
        out.append("- _(differs by host; the most common one is shown)_")
    return "\n".join(out)


def _noted(note: str, more: str) -> str:
    return f"_{note}_" + (f"\n\n{more}" if more else "")


def classify(run: RunResult, classes: list[str]) -> dict[str, str]:
    """host -> class: the first of `classes` the host is in; without classes, the host's smallest
    group among the planned hosts (ties by name); `unclassified` when nothing fits."""
    out = {}
    if classes:
        for name, h in run.hosts.items():
            out[name] = next((c for c in classes if c in h.groups), UNCLASSIFIED)
        return out
    size: dict[str, int] = {}
    for h in run.hosts.values():
        for g in set(h.groups) - _SKIP_GROUPS:
            size[g] = size.get(g, 0) + 1
    for name, h in run.hosts.items():
        groups = sorted(set(h.groups) - _SKIP_GROUPS, key=lambda g: (size[g], g))
        out[name] = groups[0] if groups else UNCLASSIFIED
    return out


def task_name(task: str, role: str | None) -> str:
    """Ansible names a role's tasks `role : task`; the report shows the role separately."""
    if role and task.startswith(f"{role} : "):
        return task[len(role) + 3:]
    return task


def _delta(a: str, b: str) -> tuple[int, str]:
    lines = list(difflib.unified_diff(a.splitlines(), b.splitlines(), "peers", "this host", lineterm="", n=1))
    changed = sum(1 for x in lines[2:] if x[:1] in "+-")
    return changed, "\n".join(lines)


def build(run: RunResult, scope: Scope | None, classes: list[str], red: Redactor,
          explicit: dict | None = None) -> Report:
    exp = expectation(scope, explicit)
    cls = classify(run, classes)
    members: dict[str, list[str]] = {}
    for h, c in sorted(cls.items()):
        members.setdefault(c, []).append(h)

    changes: dict[tuple, Change] = {}
    # Per change: raw fingerprint -> [raw text, masked text, note, hosts, its results]. Hosts with the very same
    # diff share a variant; hosts whose diffs differ only by their own names are merged after.
    raw: dict[tuple, dict[str, list]] = {}
    by_host: dict[str, list[tuple[str, TaskChange]]] = {}
    for c in run.changes:
        if c.status == "deferred":
            continue  # #154: its own section (deferred_section), never "unexpected"
        host = red.text(c.host)
        task = _mask_host(red.text(task_name(c.task, c.role)), host)
        key = (c.status, c.role, task)
        if key not in changes:
            changes[key] = Change(f"C{len(changes) + 1}", c.status, c.role, task)
            raw[key] = {}
        text, note = _diff_text(c, red)
        fp = hashlib.sha256(f"{note}\0{text}".encode()).hexdigest()[:12]
        entry = raw[key].setdefault(fp, [text, _mask_host(text, host), note, [], []])
        if c.host not in entry[3]:
            entry[3].append(c.host)
        entry[4].append(c)
        by_host.setdefault(c.host, []).append((changes[key].id, c))
    out = []
    for key, ch in changes.items():
        merged: dict[str, Variant] = {}
        results: dict[int, list[TaskChange]] = {}  # of each variant
        for fp, (text, masked, note, hosts, own) in raw[key].items():
            if masked != text and len(hosts) == 1:  # host-specific: compare without the host's name
                mfp = "m" + hashlib.sha256(f"{note}\0{masked}".encode()).hexdigest()[:11]
                v = merged.setdefault(mfp, Variant(mfp, masked, note=note))
            else:
                v = merged.setdefault(fp, Variant(fp, text, note=note))
            v.hosts.extend(h for h in hosts if h not in v.hosts)
            results.setdefault(id(v), []).extend(own)
        # A masked variant that ended up with one host shows that host's own text.
        for mfp, v in list(merged.items()):
            if mfp.startswith("m") and len(v.hosts) == 1:
                fp0 = next(f for f, e in raw[key].items() if e[3] == v.hosts)
                v.text, v.fp = raw[key][fp0][0], fp0
        for v in merged.values():
            if not v.text and ch.status == "changed":
                v.more = _more(results[id(v)], red)
        ch.variants = sorted(merged.values(), key=lambda v: (-len(v.hosts), v.fp))
        out.append(ch)

    items: list[Item] = []
    for ch in out:
        if ch.status != "changed":
            hosts = ch.hosts
            text = "\n\n".join(v.text for v in ch.variants if v.text)
            note = "; ".join(dict.fromkeys(v.note for v in ch.variants if v.note and not v.text))
            items.append(Item(ch.status, ch, hosts, text=text, note=note))
            ch.expected = False
            continue
        outside, drift = [], []
        for h in ch.hosts:
            groups = run.hosts[h].groups if h in run.hosts else []
            if exp.classes and cls.get(h, UNCLASSIFIED) not in exp.classes:
                outside.append(h)
            elif not exp.matches(ch.role, h, groups):
                drift.append(h)
        if outside:
            items.append(Item("outside", ch, outside, *_variant_text(ch, outside)))
        if drift:
            items.append(Item("drift", ch, drift, *_variant_text(ch, drift)))
        ch.expected = not outside and not drift
        if not ch.expected:
            continue
        # Inside each class: a host whose diff differs from the class majority, and peers that miss it.
        for c, peers in members.items():
            if c == UNCLASSIFIED:
                continue
            here = [(v, [h for h in v.hosts if cls.get(h) == c]) for v in ch.variants]
            here = [(v, hs) for v, hs in here if hs]
            if not here:
                continue
            here.sort(key=lambda x: (-len(x[1]), x[0].fp))
            main, main_hosts = here[0]
            if len(here) > 1 and len(main_hosts) >= 2:
                for v, hs in here[1:]:
                    n, delta = _delta(main.text or main.note, v.text or v.note)
                    items.append(Item("divergent", ch, hs, f"{c}, {n}-line delta", delta))
            covered = sum(len(hs) for _, hs in here)
            reached = [h for h in peers if run.hosts[h].state in ("ok", "changed")]
            missing = [h for h in reached if h not in ch.hosts]
            if missing and covered >= 2 and len(missing) < covered:
                items.append(Item("gap", ch, missing, f"{c}: {covered}/{len(peers)} get it", main.text, main.note, main.more))
    items.sort(key=lambda i: (_RANK[i.kind], i.change.id))

    sigs: dict[str, dict[tuple, list[str]]] = {}
    for h in run.hosts:
        sig = (run.hosts[h].state,) + tuple(sorted(
            (ch.id, v.fp) for ch in out for v in ch.variants if h in v.hosts))
        sigs.setdefault(cls.get(h, UNCLASSIFIED), {}).setdefault(sig, []).append(h)
    cohorts = {c: sorted((sorted(hs) for hs in groups.values()), key=lambda hs: (-len(hs), hs))
               for c, groups in sorted(sigs.items())}
    return Report(run, cls, members, out, items, cohorts, exp, by_host)


def _variant_text(ch: Change, hosts: list[str]) -> tuple[str, str, str, str]:
    """(detail, text, note, more) of the variants these hosts got."""
    vs = [v for v in ch.variants if set(v.hosts) & set(hosts)]
    detail = f"{len(vs)} variants" if len(vs) > 1 else ""
    text = "\n\n".join(v.text for v in vs if v.text)
    note = "; ".join(dict.fromkeys(v.note for v in vs if v.note and not v.text))
    more = "\n".join(dict.fromkeys(v.more for v in vs if v.more and not v.text))
    return detail, text, note, more


# ---- rendering -----------------------------------------------------------------------------------


def _hosts(hosts: list[str], red: Redactor, limit: int = 6) -> str:
    shown = [code(red.text(h)) for h in sorted(hosts)[:limit]]
    more = len(hosts) - limit
    return ", ".join(shown) + (f" +{more} more" if more > 0 else "")


def verdict(report: Report, action: str = "plan") -> str:
    run = report.run
    t = run.totals()
    distinct = sum(1 for c in report.changes if c.status == "changed")
    tasks = sum(len(v.hosts) for c in report.changes if c.status == "changed" for v in c.variants)
    if action == "plan":
        head = "**✅ plan is clean**" if run.clean else "**❌ plan is not clean** (apply will be refused)"
    else:
        head = "**✅ applied**" if run.clean else "**❌ apply had failures**"
    parts = [head, f"{t['changed']}/{t['hosts']} hosts change", f"{distinct} distinct changes ({tasks} task results)"]
    if t.get("deferred"):
        parts.append(f"⏳ {t['deferred']} deferred")
    if report.items:
        parts.append(f"⚠️ {len(report.items)} unexpected")
    return " · ".join(parts)


def _left(until: str, now: float) -> str:
    try:
        at = datetime.strptime(until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return ""
    secs = int(at - now)
    if secs <= 0:
        return "due now"
    h, m = divmod((secs + 59) // 60, 60)
    return f"~{h}h {m}m left" if h else f"~{m}m left"


def deferred_lines(deferred: dict, red: Redactor, now: float | None = None) -> list[str]:
    """One line per deferred host (#154): every reason as given, and the ETA when the guard named one.
    Reasons are the guard's own text: redacted and escaped, never interpreted."""
    now = time.time() if now is None else now
    out = []
    for host in sorted(deferred):
        d = deferred[host] or {}
        reasons = "; ".join(inline(red.text(r)) for r in d.get("reasons") or [])
        until = d.get("until")
        eta = f" · until {code(until)} ({_left(until, now)})" if isinstance(until, str) and until else \
            " · no ETA (re-check on the normal schedule)"
        out.append(f"- {code(red.text(host))}: {reasons}{eta}")
    return out


def deferred_section(run: RunResult, red: Redactor, action: str = "plan", now: float | None = None) -> str:
    if not run.deferred:
        return ""
    what = ("apply will skip them; plan again once they're free" if action == "plan"
            else "not applied; plan and apply again once they're free")
    return f"#### ⏳ Deferred ({len(run.deferred)}): {what}\n\n" + "\n".join(deferred_lines(run.deferred, red, now))


def _class_line(report: Report) -> str:
    if not report.members:
        return ""
    return "**Classes:** " + " · ".join(f"{code(c)} {len(hs)}" for c, hs in sorted(report.members.items()))


def _only_expected(report: Report) -> str:
    roles: dict[str | None, list[str]] = {}
    for ch in report.changes:
        if ch.status == "changed":
            roles.setdefault(ch.role, []).extend(ch.hosts)
    if not roles:
        return "✅ **Only what you expected:** nothing changes."
    parts = []
    for role, hosts in sorted(roles.items(), key=lambda x: str(x[0])):
        parts.append(f"{code(role or 'tasks')} on {report.coverage(sorted(set(hosts)))}")
    if len(parts) > 8:
        parts = parts[:8] + [f"+{len(parts) - 8} more roles"]
    return "✅ **Only what you expected:** " + ", ".join(parts) + "."


def _item_line(item: Item, report: Report, red: Redactor) -> str:
    ch = item.change
    what = f"{code(ch.role)}: {inline(ch.task)}" if ch.role else inline(ch.task)
    where = report.coverage(item.hosts) if item.kind in ("drift", "outside") else _hosts(item.hosts, red)
    extra = f" ({inline(item.detail)})" if item.detail else ""
    return f"{KIND_ICON[item.kind]} **{KIND_LABEL[item.kind]}:** {what} → {where}{extra}"


def _summary_text(item_or_change) -> str:
    return inline(item_or_change)


def _details(summary_html: str, body: str) -> str:
    return f"<details><summary>{summary_html}</summary>\n\n{body}\n\n</details>"


def _drill(text: str, note: str = "") -> str:
    """`note` is ferry's own text (markdown-safe); `text` is host-derived and goes in a fence."""
    if text:
        return fence(text, "diff")
    return f"_{note or 'no diff'}_"


@dataclass
class _Block:
    line: str  # always shown
    body: str  # optional drill-down (shown when the budget allows)
    order: int
    extra: str = ""  # below the body, once every body that fits is in


_LEFT_OUT = "_What some tasks without a diff were asked to do is only in the full report._"


def _fit(blocks: list[_Block], budget: int, summary_of, extra: int = 0) -> tuple[list[str], int, int, list[str]]:
    """Every block's line is kept; drill-downs are added smallest first while the budget allows. The blocks' extras
    never compete with those: they are added the same way within `extra` characters of their own.
    Returns the rendered blocks in their order, how many drill-downs were left out, the characters that extras took,
    and the extras that were left out."""
    used = sum(len(b.line) + 2 for b in blocks)
    bodies = {}
    for b in sorted((b for b in blocks if b.body), key=lambda b: len(b.body)):
        cost = len(_details(summary_of(b), b.body)) - len(b.line)
        if used + cost <= budget:
            used += cost
            bodies[b.order] = b.body
    left = sum(1 for b in blocks if b.body and b.order not in bodies)
    grew, missing = 0, []
    for b in sorted((b for b in blocks if b.extra), key=lambda b: len(b.extra)):
        shown = bodies.get(b.order, "")
        full = "\n\n".join(x for x in (shown, b.extra) if x)
        cost = len(_details(summary_of(b), full)) - len(_details(summary_of(b), shown) if shown else b.line)
        if grew + cost <= extra:
            grew += cost
            bodies[b.order] = full
        else:
            missing.append(b.extra)
    out = [_details(summary_of(b), bodies[b.order]) if b.order in bodies else b.line for b in blocks]
    return out, left, grew, missing


def _strip_md_line(line: str) -> str:
    """A list line used as a <summary> (HTML, where markdown doesn't render): drop the leading "- ",
    and turn ferry's own **bold** and the `code` spans of code() (safe charset only) into tags."""
    line = line[2:] if line.startswith("- ") else line
    line = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", line)
    return re.sub(r"`([A-Za-z0-9_.,:/=+ -]+)`", r"<code>\1</code>", line)


def _change_line(ch: Change, report: Report, red: Redactor) -> tuple[str, str]:
    main = ch.variants[0]
    size = f"{main.lines}-line diff" if main.text else (main.note or "no diff")
    differs = f", {len(ch.variants) - 1} other variant(s)" if len(ch.variants) > 1 else ""
    line = f"- {inline(ch.task)} → {report.coverage(ch.hosts)} · {size}{differs}"
    body = ""
    if main.text and main.lines <= COMMENT_DIFF_LINES:
        body = fence(main.text, "diff")
    return line, body


def comment(report: Report, head: str, tail: str, budget: int, red: Redactor, scope_md: str,
            report_link: str = "", action: str = "plan", audit_link: str = "") -> str:
    """The short comment: verdict, Unexpected first, the deduped expected changes (collapsed),
    cohorts, scope, the link to the full report. Within `budget` characters, tail included.

    What tasks without a diff were asked to do comes last: it only gets the room that the rest leaves."""
    rest = (report, head, tail, budget, red, scope_md, report_link, action, audit_link)
    text = _comment(*rest)
    spare = budget - len(text)
    return _comment(*rest, extra=spare) if spare > 0 and any(v.more for ch in report.changes for v in ch.variants) else text


def _comment(report: Report, head: str, tail: str, budget: int, red: Redactor, scope_md: str,
             report_link: str, action: str, audit_link: str, extra: int = 0) -> str:
    extra -= len(_LEFT_OUT) + 2
    left_out: list[str] = []
    top = [head, verdict(report, action)]
    cl = _class_line(report)
    if cl:
        top.append(cl)
    src = "from this change's files" if report.expect.source == "derived" else "from `ferry-expect:`"
    top.append(f"**Expected** ({src}): {report.expect.describe()}")
    link = " · ".join(x for x in (f"🔒 **Audit:** {audit_link}" if audit_link else "",
                                   f"📄 **Full report:** {report_link}" if report_link else "") if x)
    cohorts = cohort_line(report)
    fixed = "\n\n".join(top) + "\n\n" + "\n\n".join(x for x in (cohorts, scope_md, link) if x) + tail
    room = max(budget - len(fixed) - 300, 1000)

    # Unexpected first: every item's line, diffs as the budget allows (they come before expected diffs).
    sections = []
    dsec = deferred_section(report.run, red, action)
    if dsec:
        sections.append(dsec)
    if report.items:
        blocks = []
        for i, item in enumerate(report.items):
            if item.text and len(item.text.splitlines()) <= COMMENT_DIFF_LINES * 2:
                body = _drill(item.text) if item.kind not in _RANK or _RANK[item.kind] else fence(item.text)
            else:
                body = _noted(item.note, "") if item.note and not item.text else ""
            blocks.append(_Block("- " + _item_line(item, report, red), body, i, "" if item.text else item.more))
        rendered, left, grew, missing = _fit(blocks, room // 2 if len(report.changes) > len(report.items) else room,
                                             lambda b: _strip_md_line(b.line), extra)
        extra, left_out, room = extra - grew, left_out + missing, room + grew  # the diffs below keep their room
        unexpected = "#### ⚠️ Unexpected\n\n" + "\n\n".join(rendered)
        if left:
            unexpected += f"\n\n_{left} diff(s) only in the full report._"
        sections.append(unexpected)
    else:
        sections.append(_only_expected(report))
    room -= sum(len(s) for s in sections)

    expected = [ch for ch in report.changes if ch.expected]
    if expected:
        blocks, roles = [], {}
        for ch in expected:
            roles.setdefault(ch.role, []).append(ch)
        n = 0
        lines_by_role = []
        for role, chs in roles.items():
            lines_by_role.append((role, len(blocks), len(chs)))
            for ch in chs:
                line, body = _change_line(ch, report, red)
                main = ch.variants[0]
                blocks.append(_Block(line, body, n, "" if main.text else main.more))
                n += 1
        overhead = 200 + sum(len(f"**{code(r or 'tasks')}** ({k})\n\n") + 2 * k for r, _, k in lines_by_role)
        rendered, left, _, missing = _fit(blocks, max(room - overhead, 0), lambda b: _strip_md_line(b.line), extra)
        left_out += missing
        parts = []
        for role, start, k in lines_by_role:
            parts.append(f"**{code(role or 'tasks')}** ({k})\n\n" + "\n\n".join(rendered[start:start + k]))
        total = sum(len(ch.hosts) for ch in expected)
        body = "\n\n".join(parts)
        if left:
            body += f"\n\n_{left} diff(s) only in the full report._"
        sections.append(_details(f"✔ As expected: {len(expected)} distinct changes, {total} task results", body))
    if extra > 0 and any(more not in "\n\n".join(sections) for more in left_out):
        sections.append(_LEFT_OUT)

    text = "\n\n".join(top) + "\n\n" + "\n\n".join(sections)
    text += "\n\n" + "\n\n".join(x for x in (cohorts, scope_md, link) if x)
    return text + tail


def cohort_line(report: Report) -> str:
    """`pi: A=3 (1 change) · B=1 (43)`: hosts of a class with identical plans."""
    if not report.cohorts:
        return ""
    count = {h: len(v) for h, v in report.by_host.items()}
    parts = []
    for c, groups in report.cohorts.items():
        cells = []
        for i, hs in enumerate(groups[:6]):
            label = chr(ord("A") + i)
            n = count.get(hs[0], 0)
            cells.append(f"{label}={len(hs)} ({n} change{'s' if n != 1 else ''})")
        if len(groups) > 6:
            cells.append(f"+{len(groups) - 6} more")
        parts.append(f"{code(c)} " + " ".join(cells))
    return "**Cohorts:** " + " · ".join(parts)


def scope_line(scope: Scope, red: Redactor, limit_md: str = "") -> str:
    """Scope with its reasons collapsed; ignored files are counted, not listed (#146)."""
    shown = [(f, why) for f, why in scope.reasons if why != "ignored"]
    ignored = len(scope.reasons) - len(shown)
    lines = [f"- {inline(red.text(f))}: {inline(red.text(why))}" for f, why in shown[:60]]
    if len(shown) > 60:
        lines.append(f"- _{len(shown) - 60} more file(s) in the full report_")
    if ignored:
        lines.append(f"- _{ignored} ignored file(s) (docs, CI)_")
    desc = inline(red.text(scope.describe()))[:300] + limit_md
    return f"**Scope:** {desc} · {len(scope.reasons)} changed file(s)\n\n" + _details(
        "why", "\n".join(lines) or "_no changed files_")


# ---- the full report -----------------------------------------------------------------------------


def full(report: Report, title: str, red: Redactor, scope: Scope | None = None, plain: bool = False,
         action: str = "plan") -> str:
    """Every task result of every host, deduplicated by change, plus the cohort and host tables.
    Markdown (for a GitHub check run); `plain`: no escaping, for a downloaded file."""
    esc = (lambda s: " ".join(str(s or "").split())) if plain else inline
    out = [f"# {esc(title)}", verdict(report, action)]
    if report.members:
        out.append("Classes: " + ", ".join(f"{esc(c)} {len(h)}" for c, h in sorted(report.members.items())))
    out.append(f"Expected ({report.expect.source}): " + (
        report.expect.describe() if not plain else _plain_expect(report.expect)))
    if report.expect.unattributed:
        out.append("Changed files ferry can't tie to a role or host: "
                   + ", ".join(esc(red.text(f)) for f in report.expect.unattributed))
    out.append("## Unexpected")
    if not report.items:
        out.append("Nothing: only what you expected.")
    for item in report.items:
        ch = item.change
        out.append(f"### {KIND_LABEL[item.kind]}: {esc(ch.label)} ({ch.id})")
        out.append("Hosts: " + ", ".join(esc(red.text(h)) for h in sorted(item.hosts))
                   + (f" ({esc(item.detail)})" if item.detail else ""))
        if item.text:
            out.append(fence(item.text, "diff" if _RANK[item.kind] else ""))
        elif item.note:
            out.append(_noted(item.note, item.more))
    out.append("## Changes")
    for ch in report.changes:
        out.append(f"### {ch.id} {ICON.get(ch.status, '')} {esc(ch.label)}")
        out.append(f"{ch.status} on {report.coverage(ch.hosts)}" + ("" if ch.expected else " (unexpected)"))
        for i, v in enumerate(ch.variants):
            tag = f"variant {i + 1}: " if len(ch.variants) > 1 else ""
            out.append(f"{tag}{len(v.hosts)} host(s): " + ", ".join(esc(red.text(h)) for h in sorted(v.hosts)))
            out.append(fence(v.text, "diff") if v.text else _noted(v.note or "no diff", v.more))
    out.append("## Cohorts")
    out.append("| class | cohort | hosts | changes |\n|---|---|---|---|")
    count = {h: len(v) for h, v in report.by_host.items()}
    rows = []
    for c, groups in report.cohorts.items():
        for i, hs in enumerate(groups):
            rows.append(f"| {esc(c)} | {chr(ord('A') + i) if i < 26 else i} | "
                        f"{', '.join(esc(red.text(h)) for h in hs)} | {count.get(hs[0], 0)} |")
    out[-1] += "\n" + "\n".join(rows)
    out.append("## Hosts")
    rows = ["| host | class | state | changed | failed |", "|---|---|---|---|---|"]
    for name in sorted(report.run.hosts):
        h = report.run.hosts[name]
        state = h.state + (f" ({esc(red.text(h.blocked))})" if h.blocked else "")
        if h.deferred:
            state += f" ({esc('; '.join(red.text(r) for r in h.deferred.get('reasons') or []))}" + (
                f", until {esc(h.deferred['until'])})" if h.deferred.get("until") else ")")
        rows.append(f"| {esc(red.text(name))} | {esc(report.classes.get(name, UNCLASSIFIED))} | "
                    f"{ICON.get(h.state, '')} {state} | {h.changed} | {h.failed} |")
    out.append("\n".join(rows))
    out.append("## Task results by host")
    for name in sorted(report.by_host):
        lines = [f"### {esc(red.text(name))}"]
        for cid, c in report.by_host[name]:
            lines.append(f"- {ICON.get(c.status, '')} {c.status}: {esc(red.text(task_name(c.task, c.role)))}"
                         + (f" ({esc(c.role)})" if c.role else "") + f" → {cid}")
        out.append("\n".join(lines))
    if scope is not None:
        out.append("## Scope")
        out.append(esc(red.text(scope.describe())))
        out.append("\n".join(f"- {esc(red.text(f))}: {esc(red.text(why))}" for f, why in scope.reasons)
                   or "_no changed files_")
    return "\n\n".join(out) + "\n"


def _plain_expect(exp: Expectation) -> str:
    return exp.describe().replace("`", "")
