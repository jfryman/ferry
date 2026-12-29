"""Live run view (#156): `/runs/<id>` shows a run while it happens, then becomes its audit record.

Shape:

- **One producer.** The runner hands each ferry_events line to the run's `LiveRun.feed` as ansible writes
  it (runner.py tails the events file; the executor forwards the lines on its socket). `feed` redacts the
  event exactly as the audit record does (`audit._sanitized_event`, `audit._diff_parts`, the job's
  Redactor), folds it into a `LiveModel`, and turns what changed into a few *patches*: small HTML
  fragments for the page, rendered here once.
- **Append-only log.** Every patch gets the next sequence number and is written to the run's log
  (`AuditStore.live_events`, insert-only). The SSE id is the sequence number, so `Last-Event-ID` resumes
  from the log, and a late joiner gets the server-rendered page at sequence N, then the tail from N.
- **In-process fan-out.** Subscribers wait on the run's condition variable and read the in-memory list:
  N browsers never mean N reads of the executor or N database polls. One process only; if ferry ever runs
  several replicas, `LiveHub` is the seam to swap for an external pub/sub (the HTTP side stays).
- **Seal in place.** When the record is stored, the run's last patch is `seal` (its sha256 and verdict).
  The page fetches the sealed page and swaps it in, keeping scroll position and whatever was open.

ok and skipped results are counted, never sent one by one; a diff is sent once per distinct change
variant; the class board and the bar are re-rendered at most a few times a second.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import threading
import time
from dataclasses import dataclass, field

from .report import UNCLASSIFIED, _mask_host, task_name
from .results import parse_defer
from .sanitize import Redactor

log = logging.getLogger("ferry.live")

HEARTBEAT_SECONDS = 15.0
THROTTLE_SECONDS = 0.5
STREAM_GAP_SECONDS = 0.25     # a viewer's stream wakes at most this often (patches batch up meanwhile)
KEEP_SEALED_SECONDS = 600.0  # a sealed run stays in memory this long for streams still attached
BOARD_CHIPS_MAX = 12          # a class this small shows every host as a chip; larger ones show counts
ETA_RUNS = 5                  # the ETA comes from the last this many runs of the same action/inventory/scope
ETA_MIN_RUNS = 3              # ... and is not shown with fewer


def _e(s) -> str:
    return html.escape("" if s is None else str(s), quote=True)


def slug(prefix: str, name: str) -> str:
    """A DOM id for a host or other free-form name."""
    return f"{prefix}-{hashlib.sha256(name.encode()).hexdigest()[:12]}"


def duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    m, s = divmod(seconds, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def _plural(action) -> str:
    """plan -> plans, apply -> applies, catch-up apply -> catch-up applies."""
    action = str(action or "run")
    return action[:-1] + "ies" if action.endswith("y") else action + "s"


def _mins(seconds: float) -> int:
    return max(1, round(seconds / 60))


def eta_from(history: list[float]) -> dict | None:
    """The middle half of earlier runs' wall times, or None with fewer than ETA_MIN_RUNS of them."""
    if len(history) < ETA_MIN_RUNS:
        return None
    xs = sorted(history[:ETA_RUNS])
    n = len(xs)

    def q(p):
        i = p * (n - 1)
        lo, hi = int(i), min(int(i) + 1, n - 1)
        return xs[lo] + (xs[hi] - xs[lo]) * (i - lo)

    lo, hi = q(0.25), q(0.75)
    return {"lo": round(lo, 1), "hi": round(hi, 1), "runs": n,
            "usually": f"{_mins(lo)}–{_mins(hi)} min" if _mins(lo) != _mins(hi) else f"{_mins(lo)} min"}


GLYPH = {"waiting": "◌", "running": "▶", "ok": "✓", "changed": "±", "failed": "✕", "unreachable": "⚠",
         "deferred": "⏳", "blocked": "⛔", "slow": "◔"}
WORD = {"waiting": "waiting", "running": "running", "ok": "ok", "changed": "changed", "failed": "failed",
        "unreachable": "unreachable", "deferred": "deferred", "blocked": "blocked"}
BAD = ("failed", "unreachable")
LOOK = ("failed", "unreachable", "deferred", "blocked")
STATE_WORD = {"preparing": "Preparing", "planning": "Planning", "applying": "Applying"}


@dataclass
class _Change:
    id: str
    status: str
    role: str | None
    label: str
    hosts: list[str] = field(default_factory=list)
    variants: dict[str, list[str]] = field(default_factory=dict)  # fp -> hosts
    expected: bool = True
    drift: list[str] = field(default_factory=list)


class LiveModel:
    """What the page shows, folded from the run's events. Mirrors results.parse_events and the
    change keys of report.build, so the live rows are the sealed record's rows."""

    def __init__(self, red: Redactor, busy_marker: str, classes: list[str] | None = None,
                 expect: dict | None = None):
        self.red = red
        self.busy_marker = busy_marker
        self.classes = list(classes or [])
        exp = expect or {}
        self.exp_roles = set(exp.get("roles") or [])
        self.exp_hosts = set(exp.get("hosts") or [])
        self.exp_groups = set(exp.get("groups") or [])
        self.exp_classes = set(exp.get("classes") or [])
        self.exp_any = expect is None or "all" in self.exp_groups
        self.tasks = 0
        self.task: dict | None = None
        self.play_hosts: list[str] = []
        self.active: set[str] = set()
        self.hosts: dict[str, dict] = {}
        self.changes: dict[tuple, _Change] = {}
        self.items: dict[str, dict] = {}   # unexpected, by DOM id, in arrival order
        self.counts = {"ok": 0, "changed": 0, "failed": 0, "skipped": 0, "unreachable": 0}
        self.defer_seen: dict[str, object] = {}
        self.first_failure: str | None = None
        self._last_task_raw = None

    # ---- folding ----

    def host(self, name: str) -> dict:
        h = self.hosts.get(name)
        if h is None:
            h = self.hosts[name] = {"status": "waiting", "changed": 0, "groups": [], "msg": ""}
        return h

    def cls(self, name: str) -> str:
        groups = self.hosts.get(name, {}).get("groups") or []
        if self.classes:
            return next((c for c in self.classes if c in groups), UNCLASSIFIED)
        size: dict[str, int] = {}
        for h in self.hosts.values():
            for g in set(h["groups"]) - {"all", "ungrouped"}:
                size[g] = size.get(g, 0) + 1
        mine = sorted(set(groups) - {"all", "ungrouped"}, key=lambda g: (size.get(g, 0), g))
        return mine[0] if mine else UNCLASSIFIED

    def expected(self, role: str | None, host: str) -> tuple[bool, str]:
        """(expected, why-not): as report.build, without the divergence/gap checks the record adds."""
        if self.exp_classes and self.cls(host) not in self.exp_classes:
            return False, "outside"
        groups = set(self.hosts.get(host, {}).get("groups") or [])
        if (self.exp_any or (role and role in self.exp_roles) or host in self.exp_hosts
                or groups & self.exp_groups):
            return True, ""
        return False, "drift"

    def apply(self, ev: dict, now: float) -> list[tuple[str, object]]:
        """Fold one raw event in; returns what changed: ("task"|"host"|"change"|"variant"|"cover"|"item", ...)."""
        kind = ev.get("type")
        out: list[tuple[str, object]] = []
        if kind == "play":
            hosts = ev.get("hosts")
            if isinstance(hosts, list):
                self.play_hosts = [self.red.text(str(h)) for h in hosts][:5000]
                for name in self.play_hosts:
                    self.host(name)
                self.active = {h for h in self.play_hosts if self.hosts[h]["status"] not in LOOK}
                out.append(("board", None))
            return out
        if kind == "task":
            self._last_task_raw = ev.get("task")
            self.tasks += 1
            role = ev.get("role") if isinstance(ev.get("role"), str) else None
            name = task_name(str(ev.get("task") or ""), role)
            self.task = {"n": self.tasks, "name": self.red.text(name), "role": self.red.text(role) if role else None,
                         "started": float(ev.get("t") or now), "answered": set(), "last": None,
                         "targets": sorted(self.active) if self.active else None,
                         "handler": bool(ev.get("handler"))}
            for name in self.active:
                if self.hosts[name]["status"] == "waiting":
                    self.hosts[name]["status"] = "running"
            out.append(("task", None))
            return out
        if kind != "result":
            return out
        status = str(ev.get("status") or "")
        raw_host = str(ev.get("host") or "?")
        if status == "ok" and str(ev.get("task") or "").startswith("ferry_") and raw_host == "localhost":
            return out
        role = ev.get("role") if isinstance(ev.get("role"), str) else None
        tname = self.red.text(task_name(str(ev.get("task") or ""), role))
        if self.task is None or (self.task["name"] != tname and ev.get("task") != self._last_task_raw):
            # A result whose task start wasn't seen (events from before task events, a recording):
            # its task starts here.
            out += self.apply({"type": "task", "task": ev.get("task"), "role": role, "t": ev.get("t")}, now)
        name = self.red.text(raw_host)
        h = self.host(name)
        before = h["status"]
        if isinstance(ev.get("groups"), list) and not h["groups"]:
            h["groups"] = [str(g) for g in ev["groups"]]
        if self.task is not None:
            self.task["answered"].add(name)
            self.task["last"] = float(ev.get("t") or now)
        if h["status"] in ("waiting", "running"):
            h["status"] = "running"
        if "defer" in ev:
            self.defer_seen[name] = ev["defer"]
        msg = ev.get("msg")
        if isinstance(msg, (dict, list)):
            msg = json.dumps(msg, indent=2, sort_keys=True)
        msg = "" if ev.get("no_log") or msg in (None, "") else self.red.text(str(msg))
        if status == "failed" and name in self.defer_seen:
            d = parse_defer(self.defer_seen[name])
            if d is not None:
                h["status"], h["deferred"] = "deferred", {"reasons": [self.red.text(r) for r in d["reasons"]],
                                                           "until": d.get("until")}
                self.active.discard(name)
                out += [("host", name), ("item", self._item_deferred(name))]
                return out
        if status == "failed" and isinstance(msg, str) and msg.startswith(self.busy_marker):
            h["status"], h["msg"] = "blocked", msg[len(self.busy_marker):].lstrip(": ").strip() or "busy"
            self.active.discard(name)
            out += self._change(name, ev, "blocked", h["msg"])
            out += [("host", name), ("item", self._item_host(name, ev))]
            return out
        if status in ("ok", "skipped", "ignored"):
            self.counts["skipped" if status == "skipped" else "ok"] += 1
            if before != h["status"]:
                out.append(("host", name))
            out.append(("progress", None))
            return out
        if status in BAD:
            self.counts[status] += 1
            h["status"], h["msg"] = status, msg
            self.active.discard(name)
            if self.first_failure is None:
                self.first_failure = name
            out += self._change(name, ev, status, msg)
            out += [("host", name), ("item", self._item_host(name, ev))]
            return out
        if status == "changed":
            self.counts["changed"] += 1
            h["changed"] += 1
            if h["status"] == "running":
                h["status"] = "changed"
            out += self._change(name, ev)
            out.append(("host", name))
        return out

    def _change(self, host: str, ev: dict, status: str = "changed", msg: str = "") -> list[tuple[str, object]]:
        """A distinct change (report.build's key: status, role, task with the host's name masked), so the
        ids are the sealed record's: failed/unreachable/blocked results are rows too."""
        from .audit import _diff_parts
        role = ev.get("role") if isinstance(ev.get("role"), str) else None
        label = _mask_host(self.red.text(task_name(str(ev.get("task") or ""), role)), host)
        key = (status, role, label)
        out: list[tuple[str, object]] = []
        ch = self.changes.get(key)
        if ch is None:
            ch = self.changes[key] = _Change(f"C{len(self.changes) + 1}", status,
                                             self.red.text(role) if role else None, label)
            if status != "changed":
                ch.expected = False
            out.append(("change", ch))
        if ev.get("no_log"):
            text = f"{status}, details hidden (no_log)"
        elif status != "changed":
            text = msg
        else:
            target = ev.get("target") if isinstance(ev.get("target"), str) else None
            text = "\n".join(_diff_parts(ev.get("diff"), target, self.red)) or ""
        masked = _mask_host(text, host)
        fp = hashlib.sha256(masked.encode()).hexdigest()[:12]
        if host not in ch.hosts:
            ch.hosts.append(host)
        if fp not in ch.variants:
            ch.variants[fp] = [host]
            out.append(("variant", (ch, fp, text)))
        elif host not in ch.variants[fp]:
            ch.variants[fp].append(host)
        if status != "changed":
            out.append(("cover", ch))
            return out
        ok, why = self.expected(role, host)
        if not ok:
            ch.expected = False
            if host not in ch.drift:
                ch.drift.append(host)
            if f"ux-{ch.id}" not in self.items:
                out.append(("item", self._item_change(ch, why)))
        out.append(("cover", ch))
        return out

    def _item_host(self, name: str, ev: dict) -> str:
        h = self.hosts[name]
        iid = slug("ux-h", name)
        status = h["status"]
        task = self.red.text(task_name(str(ev.get("task") or ""), ev.get("role") if isinstance(ev.get("role"), str) else None))
        self.items[iid] = {"kind": status, "host": name, "task": task, "msg": h.get("msg") or ""}
        return iid

    def _item_deferred(self, name: str) -> str:
        iid = slug("ux-d", name)
        self.items[iid] = {"kind": "deferred", "host": name, "deferred": self.hosts[name].get("deferred") or {}}
        return iid

    def _item_change(self, ch: _Change, why: str) -> str:
        iid = f"ux-{ch.id}"
        self.items[iid] = {"kind": why, "change": ch}
        return iid

    # ---- derived ----

    def board_rows(self) -> list[tuple[str, list[str]]]:
        members: dict[str, list[str]] = {}
        for name in sorted(self.hosts):
            members.setdefault(self.cls(name), []).append(name)
        order = [c for c in self.classes if c in members]
        order += sorted(c for c in members if c not in order and c != UNCLASSIFIED)
        if UNCLASSIFIED in members:
            order.append(UNCLASSIFIED)
        return [(c, members[c]) for c in order]

    def pending(self) -> list[str]:
        if self.task is None:
            return []
        targets = self.task["targets"] if self.task["targets"] is not None else sorted(self.active)
        return [h for h in targets if h not in self.task["answered"] and h in self.active]


# ---- rendering (fragments shared by the live page and the patches) ----------------------------------

def render_bar(run: "LiveRun", now: float) -> str:
    m = run.model
    meta = run.meta
    title = f"ferry {meta.get('action')}: {meta.get('inventory')}"
    parts = [f'<div id=bar class=bar data-started="{run.started:.3f}" data-now="{now:.3f}" data-state="{_e(run.state)}">']
    if run.state in STATE_WORD:
        parts.append(f'<div class=l1><strong class=st>▶ {_e(STATE_WORD[run.state])}</strong> · {_e(title)}'
                     f' · <span data-tick=elapsed>{_e(duration(now - run.started))}</span></div>')
        t = m.task
        total = meta.get("expected_tasks")
        if t is not None:
            of = ""
            if isinstance(total, int) and t["n"] <= total:
                of = f" of {'~' if meta.get('expected_tasks_approx') else ''}{total}"
            else:
                total = None  # past the estimate (or none): no total, no bar
            if t["targets"] is not None:
                answered, targets = len(t["answered"] & set(t["targets"])), len(t["targets"])
            else:
                answered, targets = len(t["answered"]), len(m.active) or len(m.hosts)
            pending = m.pending()
            wait = ""
            if pending and len(pending) <= 3 and answered:
                wait = (f' data-waiting="{_e(", ".join(pending))}" data-task-started="{t["started"]:.3f}"'
                        f' data-last-answer="{(t["last"] or t["started"]):.3f}"')
            role = f"{t['role']}: " if t.get("role") else ""
            parts.append(f'<div class=l2{wait}>Task {t["n"]}{of} · {_e(role)}{_e(t["name"])}'
                         f' · {answered} of {targets} hosts answered<span data-tick=waiting></span></div>')
            if isinstance(total, int) and total > 0:
                pct = min(100, round(100 * max(0, t["n"] - 1) / total))
                parts.append(f'<div class=prog aria-hidden=true><i style="width:{pct}%"></i></div>')
        else:
            parts.append('<div class=l2>No host has been touched yet.</div>')
        eta = meta.get("eta")
        if eta:
            parts.append(f'<div class=eta data-eta-lo="{eta["lo"]}" data-eta-hi="{eta["hi"]}"'
                         f' data-usually="{_e(eta["usually"])}" title="middle half of the last {eta["runs"]} runs of'
                         f' this action, inventory and scope"><span data-tick=eta>usually {_e(eta["usually"])}</span></div>')
        else:
            parts.append(f'<div class=eta>No estimate: fewer than {ETA_MIN_RUNS} earlier {_e(_plural(meta.get("action")))} of'
                         f' {_e(meta.get("inventory"))} at this scope</div>')
        parts.append(_wrong_line(m))
    else:  # ended without a record (refused late, error, restart)
        parts.append(f'<div class=l1><strong class=st>{_e(run.end_word or "Ended")}</strong> · {_e(title)}</div>')
    parts.append("</div>")
    return "".join(parts)


def _wrong_line(m: LiveModel) -> str:
    bad = [(n, h) for n, h in sorted(m.hosts.items()) if h["status"] in LOOK]
    if not bad:
        return '<div class=wrong>Nothing needs attention.</div>'
    shown = []
    for n, h in bad[:6]:
        cls = "bad" if h["status"] in BAD else "warn"
        shown.append(f'<a class={cls} href="#{slug("ux-d" if h["status"] == "deferred" else "ux-h", n)}">'
                     f'{GLYPH[h["status"]]} {_e(n)} {WORD[h["status"]]}</a>')
    more = f" +{len(bad) - 6} more" if len(bad) > 6 else ""
    return '<div class=wrong>' + " · ".join(shown) + more + "</div>"


def render_board(m: LiveModel) -> str:
    return board_html(m.board_rows(), m.hosts)


def board_html(rows_in: list[tuple[str, list[str]]], hosts: dict[str, dict]) -> str:
    """The class board: one row per class; every host as a chip in a class of BOARD_CHIPS_MAX or fewer,
    otherwise counts plus the hosts that need a look. `hosts`: name -> {"status", "changed"}."""
    rows = []
    for c, names in rows_in:
        n = {s: 0 for s in GLYPH}
        for name in names:
            n[hosts[name]["status"]] = n.get(hosts[name]["status"], 0) + 1
        counts = " · ".join(f"{GLYPH[s]} {n[s]} {WORD[s]}" for s in ("failed", "unreachable", "blocked",
                                                                    "deferred", "changed", "ok", "running", "waiting")
                            if n.get(s))
        rows.append(f'<details id="{slug("cls", c)}" class=crow><summary><strong>{_e(c)}</strong> {len(names)}'
                    f' · <span class=cnt>{_e(counts)}</span></summary>')
        if len(names) <= BOARD_CHIPS_MAX:
            show = names
        else:
            show = [x for x in names if hosts[x]["status"] in LOOK]
        chips = "".join(_chip(x, hosts[x]) for x in show)
        rows.append(f'<div class=chips>{chips}</div></details>' if chips else "</details>")
        if len(names) <= BOARD_CHIPS_MAX or show:  # chips visible without opening the row
            rows[-2] = rows[-2].replace("class=crow>", "class=crow open>", 1)
    return '<div id=board class=board>' + "".join(rows) + "</div>"


def _chip(name: str, h: dict) -> str:
    s = h["status"]
    cnt = f' · {h["changed"]}' if h.get("changed") else ""
    return (f'<a class="chip s-{_e(s)}" href="#{slug("host", name)}" title="{_e(WORD.get(s, s))}">'
            f'{GLYPH.get(s, "")} {_e(name)}{cnt}</a>')


def render_change(ch: _Change, m: LiveModel) -> str:
    return (f'<details id="ch-{ch.id}" class=chg><summary><span class=g>{GLYPH.get(ch.status, "±")}</span> '
            f'<strong>{_e(ch.id)}</strong> '
            f'{_e((ch.role + ": ") if ch.role else "")}{_e(ch.label)} · <span id="cov-{ch.id}" class=cov>'
            f'{_e(coverage(ch, m))}</span></summary><div id="chb-{ch.id}"></div></details>')


def coverage(ch: _Change, m: LiveModel) -> str:
    n = len(ch.hosts)
    if n <= 3:
        who = ", ".join(ch.hosts)
    else:
        by: dict[str, int] = {}
        for h in ch.hosts:
            by[m.cls(h)] = by.get(m.cls(h), 0) + 1
        who = ", ".join(f"{c} {k}" for c, k in sorted(by.items()))
    what = "" if ch.status == "changed" else f"{ch.status} on "
    return f"{what}{n} host(s): {who}" + ("" if ch.expected or ch.status != "changed" else " · unexpected")


def render_variant(ch: _Change, fp: str, text: str) -> str:
    return f'<div id="chv-{ch.id}-{fp}" class=var>{_diff_pre(text) if text else "<p><em>no diff</em></p>"}</div>'


def _diff_pre(text: str) -> str:
    lines = []
    for line in text.splitlines():
        cls = ("hunk" if line.startswith("@@") else "add" if line.startswith("+") and not line.startswith("+++")
               else "del" if line.startswith("-") and not line.startswith("---") else "")
        lines.append(f'<span class="{cls}">{_e(line)}</span>' if cls else _e(line))
    return "<pre>" + "\n".join(lines) + "</pre>"


ITEM_LABEL = {"failed": "✕ failed", "unreachable": "⚠ unreachable", "blocked": "⛔ blocked by a guard",
              "deferred": "⏳ deferred", "drift": "± not from this change", "outside": "± outside the expected classes"}


def render_item(iid: str, item: dict, m: LiveModel) -> str:
    kind = item["kind"]
    if "host" in item and kind != "deferred":
        body = (f'<p>{_e(item["host"])} stopped at <strong>{_e(item.get("task"))}</strong>. The other hosts carry on.</p>'
                + (f'<pre class=wrap>{_e(item["msg"])}</pre>' if item.get("msg") else ""))
        return (f'<details id="{iid}" class="ux k-{_e(kind)}" open><summary>{_e(ITEM_LABEL.get(kind, kind))}: '
                f'<strong>{_e(item["host"])}</strong></summary>{body}</details>')
    if kind == "deferred":
        d = item.get("deferred") or {}
        reasons = "".join(f"<li>{_e(r)}</li>" for r in d.get("reasons") or [])
        until = f" until {_e(d['until'])}" if d.get("until") else " (no ETA)"
        return (f'<details id="{iid}" class="ux k-deferred" open><summary>{ITEM_LABEL["deferred"]}: '
                f'<strong>{_e(item["host"])}</strong>{until}</summary><ul>{reasons}</ul>'
                f'<p>Skipped by this run; ferry catches it up after the merge.</p></details>')
    ch = item["change"]
    return (f'<details id="{iid}" class="ux k-{_e(kind)}" open><summary>{_e(ITEM_LABEL.get(kind, kind))}: '
            f'{_e((ch.role + ": ") if ch.role else "")}{_e(ch.label)} ({_e(ch.id)})</summary>'
            f'<p>Hosts: <span id="{iid}-hosts">{_e(", ".join(ch.drift[:20]))}</span> · '
            f'<a href="#ch-{ch.id}">the change</a></p></details>')


_UX_RANK = {"failed": 0, "unreachable": 0, "blocked": 0, "drift": 1, "outside": 1, "deferred": 2}


def so_far(m: LiveModel) -> str:
    changed = sum(1 for h in m.hosts.values() if h["changed"])
    return (f'<p id=sofar>So far: {changed}/{len(m.hosts)} hosts changed · {len(m.changes)} distinct changes · '
            f'{m.counts["ok"]} ok, {m.counts["skipped"]} skipped (counted, listed in the record)</p>')


# ---- runs and the hub -------------------------------------------------------------------------------

class LiveRun:
    """One run's live state, its patch log and its subscribers. `feed` is called by one producer."""

    def __init__(self, hub: "LiveHub", rid: str, meta: dict, red: Redactor, busy_marker: str,
                 classes: list[str] | None, expect: dict | None, started: float):
        self.hub = hub
        self.id = rid
        self.meta = meta
        self.red = red
        self.started = started
        self.state = "planning" if meta.get("action", "").endswith("plan") else "applying"
        self.model = LiveModel(red, busy_marker, classes, expect)
        self.cond = threading.Condition()
        self.log: list[tuple[int, str, str, bytes]] = []  # (seq, event name, data, the SSE frame)
        self._unsaved: list[tuple[int, str]] = []
        self.seq = 0
        self.subscribers = 0
        self.ended: float | None = None
        self.end_word = ""
        self.sealed: dict | None = None
        self._dirty: set[str] = set()
        self._covers: dict[str, _Change] = {}
        self._flushed = 0.0
        self._timer: threading.Timer | None = None
        self._lock = threading.RLock()  # the producer and the throttle timer
        self.on_first_failure = None  # callable(host) set by the service: edit the comment once
        self._failure_told = False
        self.events_in = 0
        self.variant_text: dict[tuple[str, str], str] = {}

    @property
    def over(self) -> bool:
        """Its last patch is on its way or out. `ended` comes a moment later, when that is written down."""
        return self.ended is not None or self.sealed is not None or bool(self.end_word)

    # -- producer --

    def feed(self, ev: dict) -> None:
        """One raw ferry_events event (unredacted; redacted here as the record is)."""
        if self.ended is not None or not isinstance(ev, dict):
            return
        now = self.hub.clock()
        with self._lock:
            self.events_in += 1
            try:
                changes = self.model.apply(ev, now)
            except Exception:  # noqa: BLE001 - the live view never breaks a run
                log.exception("live view: event not shown")
                return
            out: list[tuple[str, dict]] = []
            for what, obj in changes:
                if what == "task":
                    self._dirty |= {"bar", "board"}
                    out.append(("patch", {"op": "title", "text": self._title()}))
                elif what in ("progress", "board"):
                    self._dirty |= {"bar", "sofar"} if what == "progress" else {"bar", "board"}
                elif what == "host":
                    self._dirty |= {"bar", "board", "sofar"}
                elif what == "change":
                    out.append(("patch", {"op": "append", "parent": "changes", "id": f"ch-{obj.id}",
                                          "html": render_change(obj, self.model)}))
                    self._dirty.add("sofar")
                elif what == "variant":
                    ch, fp, text = obj
                    self.variant_text[(ch.id, fp)] = text
                    out.append(("patch", {"op": "append", "parent": f"chb-{ch.id}", "id": f"chv-{ch.id}-{fp}",
                                          "html": render_variant(ch, fp, text)}))
                elif what == "cover":  # coverage counts up: throttled with the bar
                    self._covers[obj.id] = obj
                    self._dirty.add("cover")
                elif what == "item":
                    item = self.model.items[obj]
                    if "change" in item:
                        out.append(("patch", {"op": "append", "parent": "ux-" + _ux_group(item["kind"]), "id": obj,
                                              "html": render_item(obj, item, self.model)}))
                    else:
                        out.append(("patch", {"op": "append", "parent": "ux-" + _ux_group(item["kind"]), "id": obj,
                                              "html": render_item(obj, item, self.model)}))
                        if item["kind"] in BAD:
                            out.append(("patch", {"op": "announce", "text": f"{item['host']} {item['kind']}"}))
                            out.append(("patch", {"op": "title", "text": self._title()}))
                    out.append(("patch", {"op": "show", "id": "ux-none", "show": False}))
            for name, data in out:
                self._emit(name, data)
            self._maybe_flush(now)
            self._publish()
        if self.model.first_failure and not self._failure_told and self.on_first_failure:
            self._failure_told = True
            try:
                self.on_first_failure(self, self.model.first_failure)
            except Exception:  # noqa: BLE001 - a comment edit never stops a run
                log.exception("live view: first-failure note")

    def _title(self) -> str:
        bad = "✕ " if self.model.first_failure else ""
        word = STATE_WORD.get(self.state, self.state)
        return f"{bad}▶ {word}: ferry {self.meta.get('action')} {self.meta.get('inventory')}"

    def _maybe_flush(self, now: float, force: bool = False) -> None:
        if not self._dirty:
            return
        if force or now - self._flushed >= THROTTLE_SECONDS:
            self._flush(now)
        elif self._timer is None:
            self._timer = threading.Timer(THROTTLE_SECONDS, self._timer_flush)
            self._timer.daemon = True
            self._timer.start()

    def _timer_flush(self) -> None:
        with self._lock:
            self._timer = None
            if self.ended is None:
                self._flush(self.hub.clock())
                self._publish()

    def _flush(self, now: float) -> None:
        dirty, self._dirty = self._dirty, set()
        self._flushed = now
        if "bar" in dirty:
            self._emit("patch", {"op": "html", "id": "bar", "html": render_bar(self, now)})
        if "board" in dirty:
            self._emit("patch", {"op": "html", "id": "board", "html": render_board(self.model)})
        if "sofar" in dirty:
            self._emit("patch", {"op": "html", "id": "sofar", "html": so_far(self.model)})
        if "cover" in dirty:
            covers, self._covers = self._covers, {}
            for ch in covers.values():
                self._emit("patch", {"op": "text", "id": f"cov-{ch.id}", "text": coverage(ch, self.model)})
                if not ch.expected:
                    self._emit("patch", {"op": "text", "id": f"ux-{ch.id}-hosts", "text": ", ".join(ch.drift[:20])
                                         + (f" +{len(ch.drift) - 20} more" if len(ch.drift) > 20 else "")})

    def _emit(self, name: str, data: dict) -> None:
        """Add a patch to the log; subscribers see it at the next _publish (one wake per burst)."""
        body = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        with self.cond:
            self.seq += 1
            seq = self.seq
            self.log.append((seq, name, body, sse(seq, name, body)))  # framed once, for every viewer
        self._unsaved.append((seq, json.dumps({"e": name, "d": body}, separators=(",", ":"))))

    def _publish(self) -> None:
        """Write what was emitted since the last call (one transaction) and wake the subscribers once."""
        rows, self._unsaved = self._unsaved, []
        if not rows:
            return
        self.hub.persist_rows(self.id, rows)
        with self.cond:
            self.cond.notify_all()

    # -- the end --

    def seal(self, sha256: str, verdict: str, url: str, extra: dict | None = None) -> None:
        with self._lock:
            if self.ended is not None:
                return
            self._cancel_timer()
            now = self.hub.clock()
            self._dirty.add("bar")
            self._flush(now)
            self.sealed = {"sha256": sha256, "verdict": verdict, "url": url}
            self._emit("seal", {"op": "seal", "sha256": sha256, "verdict": verdict, "url": url,
                                "seconds": round(now - self.started, 1)})
            self._publish()
            self._end(now, "sealed", extra)

    def end(self, word: str, reason: str = "") -> None:
        """Ended without a record: refused after it started, an error, or ferry stopped it."""
        with self._lock:
            if self.ended is not None:
                return
            self._cancel_timer()
            now = self.hub.clock()
            self.end_word = word or "Ended"
            self._emit("end", {"op": "end", "word": word, "reason": self.red.text(reason) or "",
                               "html": render_bar(self, now)})
            self._publish()
            self._end(now, "ended", None)

    def settle(self) -> None:
        """Send what the throttle holds back now (tests, and before the seal)."""
        with self._lock:
            self._cancel_timer()
            if self._dirty:
                self._flush(self.hub.clock())
            self._publish()

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _end(self, now: float, outcome: str, extra: dict | None) -> None:
        with self.cond:
            self.ended = now
            self.cond.notify_all()
        meta = {**self.meta, "tasks": self.model.tasks,
                "classes": {h: self.model.cls(h) for h in self.model.hosts},
                "class_order": [c for c, _ in self.model.board_rows()], **(extra or {})}
        self.meta = meta
        self.hub.finish(self, now, outcome, meta)

    # -- subscribers --

    def wait_after(self, seq: int, timeout: float) -> list[tuple[int, str, str, bytes]]:
        """Patches after `seq` (in order); waits up to `timeout` when there are none and the run is live."""
        with self.cond:
            if self.seq <= seq and self.ended is None:
                self.cond.wait(timeout)
            if not self.log or self.log[-1][0] <= seq:
                return []
            first = self.log[0][0]
            return self.log[max(0, seq - first + 1):]


class TooMany(Exception):
    pass


class LiveHub:
    """The in-process broker: live runs by id, the subscriber caps, the log writer.

    Multi-replica swap point: `start` / `get` / `subscribe` are all a second replica would need from a
    shared pub/sub; the HTTP side (sse) only uses them."""

    def __init__(self, store, clock=time.time, per_run: int = 100, total: int = 400,
                 heartbeat: float = HEARTBEAT_SECONDS):
        self.store = store
        self.clock = clock
        self.per_run = per_run
        self.total = total
        self.heartbeat = heartbeat
        self.gap = STREAM_GAP_SECONDS
        self.runs: dict[str, LiveRun] = {}
        self.jobs: dict[str, JobPage] = {}  # #198: the pages of jobs queued, running or just ended
        self.subscribers = 0
        self._lock = threading.Lock()
        self._pending: list[tuple[str, int, str]] = []
        self._plock = threading.Lock()

    def start(self, rid: str, *, red: Redactor, busy_marker: str, classes: list[str] | None, expect: dict | None,
              meta: dict) -> LiveRun:
        now = self.clock()
        scope = meta.get("scope") or "all"
        eta = None
        try:
            hist = self.store.live_history(meta["action"], meta["inventory"], scope, ETA_RUNS)
            eta = eta_from([float(r["ended"]) - float(r["started"]) for r in hist])
            prior = next((r["meta"].get("tasks") for r in hist if r["meta"].get("tasks")), None)
            if meta.get("expected_tasks") is None and prior:
                meta["expected_tasks"], meta["expected_tasks_approx"] = int(prior), True
        except Exception:  # noqa: BLE001
            log.exception("live view: no history for the ETA")
        meta = {**meta, "eta": eta, "scope": scope}
        run = LiveRun(self, rid, meta, red, busy_marker, classes, expect, now)
        try:
            self.store.live_begin(rid, repo=meta.get("repo") or "", change=meta.get("change"),
                                  action=meta["action"], inventory=meta["inventory"], scope=scope, started=now,
                                  meta={k: v for k, v in meta.items() if k in ("sha", "user", "expected_tasks")})
        except Exception:  # noqa: BLE001 - the run goes on without a live page
            log.exception("live view: run %s not registered", rid)
        with self._lock:
            self._sweep(now)
            self.runs[rid] = run
        with run._lock:
            run._emit("patch", {"op": "html", "id": "bar", "html": render_bar(run, now)})
            run._publish()
        return run

    def get(self, rid: str) -> LiveRun | None:
        with self._lock:
            return self.runs.get(rid)

    def running(self) -> list[LiveRun]:
        with self._lock:
            return [r for r in self.runs.values() if r.ended is None]

    def persist_rows(self, rid: str, rows: list[tuple[int, str]]) -> None:
        try:
            self.store.live_append(rid, rows)
        except Exception:  # noqa: BLE001 - memory still has it; a resume after a restart won't
            log.exception("live view: events %s/%s.. not logged", rid, rows[0][0])

    def finish(self, run: LiveRun, now: float, outcome: str, meta: dict) -> None:
        try:
            self.store.live_end(run.id, now, outcome, meta)
        except Exception:  # noqa: BLE001
            log.exception("live view: end of %s not recorded", run.id)

    def _sweep(self, now: float) -> None:
        for rid, r in list(self.runs.items()):
            if r.ended is not None and now - r.ended > KEEP_SEALED_SECONDS and r.subscribers == 0:
                del self.runs[rid]
        for pid, p in list(self.jobs.items()):
            if p.unsaved:
                self.save_job(p)
            if p.ended is not None and now - p.ended > KEEP_SEALED_SECONDS and p.subscribers == 0 and not p.unsaved:
                del self.jobs[pid]

    def recover(self) -> int:
        """At startup: runs the last process left unended were cut off by the restart."""
        n = 0
        for row in self.store.live_unended():
            self.store.live_end(row["id"], self.clock(), "interrupted")
            n += 1
        return n

    # -- a job's own page (#198) --

    def open_job(self, meta: dict, base: str = "") -> JobPage:
        """A page for a job, stored before its link goes out: a link never leads nowhere. Raises if it
        can't be stored."""
        from .audit import new_run_id
        from .job_page import JobPage, new_state
        now = self.clock()
        page = JobPage(self, new_run_id(now), new_state(meta, now), base)
        self.store.live_job_begin(page.id, page.state)
        with self._lock:
            self._sweep(now)
            self.jobs[page.id] = page
        return page

    def save_job(self, page: JobPage) -> None:
        try:
            self.store.live_job_save(page.id, page.state)
            page.unsaved = False
        except Exception:  # noqa: BLE001 - memory still has it; after a restart the page says less
            page.unsaved = True
            log.exception("job page %s not saved", page.id)

    def job(self, pid: str, base: str = "") -> JobPage | None:
        """A job's page: the one viewers follow, or, for a job of an earlier process, as it was stored."""
        with self._lock:
            page = self.jobs.get(pid)
        if page is None:
            from .job_page import JobPage
            state = self.store.live_job_get(pid)
            page = JobPage(self, pid, state, base) if state is not None else None
        return page

    def adopt_job(self, pid: str, base: str = "") -> JobPage:
        """The page of an earlier process's job, for this one to go on with: its viewers follow it here."""
        from .job_page import JobPage
        with self._lock:
            page = self.jobs.get(pid)
            if page is None:
                page = self.jobs[pid] = JobPage(self, pid, self.store.live_job_get(pid), base)
                page.late = True
                page.version = max(1, int(self.clock()))  # past any version that process gave a browser
        return page

    def job_stream(self, pid: str, last: int = 0):
        """SSE frames for a job's page after version `last`: the current state at every change, heartbeats
        while quiet. `move` tells the page to fetch itself again: it shows a run now, or the job ended
        in an earlier process."""
        with self._lock:
            page = self.jobs.get(pid)
        if page is None:
            state = self.store.live_job_get(pid)
            if state is not None and state["ended"] is None:  # not taken over yet (Service._recover_pages)
                raise TooMany("ferry restarted and doesn't know yet how this job ended")
            yield sse(None, "move", "{}")
            return
        self.acquire(page)
        try:
            head = b"retry: 3000\n\n"  # with the first frame: a stopping ferry sends no second one
            while True:
                last, frame, done = page.frame(last)
                if head or frame:
                    yield head + frame
                    if done:
                        return
                    if frame and self.gap:
                        time.sleep(self.gap)
                    head = b""
                    continue
                page.wait(last, self.heartbeat)
                yield b": hb\n\n"
        finally:
            self.release(page)

    # -- subscribing --

    def acquire(self, run: LiveRun) -> None:
        with self._lock:
            if self.subscribers >= self.total:
                raise TooMany("too many live viewers on this ferry")
            if run.subscribers >= self.per_run:
                raise TooMany("too many live viewers on this run")
            self.subscribers += 1
            run.subscribers += 1

    def release(self, run: LiveRun) -> None:
        with self._lock:
            self.subscribers -= 1
            run.subscribers -= 1

    def stream(self, rid: str, last: int = 0):
        """SSE frames (bytes) for run `rid` after sequence `last`: replay, then the tail, heartbeats while
        quiet, and the end. A run no longer in memory is replayed from its log, then closed. A run that is over
        always says so, also to a viewer who has all of its log: else the browser would ask again for ever."""
        run = self.get(rid)
        if run is None:
            row = self.store.live_get(rid)
            if row is None:
                return
            name = ""
            for seq, body in self.store.live_events(rid, last):
                try:
                    d = json.loads(body)
                except ValueError:
                    continue
                name = d.get("e") or "patch"
                yield sse(seq, name, d.get("d") or "{}")
            if name not in ("seal", "end"):
                yield self._last_word(rid, row)
            return
        self.acquire(run)
        try:
            seq = last
            if run.log and last < run.log[0][0] - 1:  # never: the memory log is whole; kept for safety
                for s, body in self.store.live_events(rid, last):
                    d = json.loads(body)
                    yield sse(s, d.get("e"), d.get("d"))
                    seq = s
            yield b"retry: 3000\n\n"
            name = ""
            while True:
                batch = run.wait_after(seq, self.heartbeat)
                if batch:
                    name = batch[-1][1]
                    yield b"".join(frame for _, _, _, frame in batch)
                    seq = batch[-1][0]
                    if run.ended is None and self.gap:
                        time.sleep(self.gap)  # one wake per viewer per gap, however busy the run
                    continue
                if run.ended is not None and seq >= run.seq:
                    if name not in ("seal", "end"):
                        yield run.log[-1][3]
                    return
                yield b": hb\n\n"
        finally:
            self.release(run)


    def _last_word(self, rid: str, row: dict) -> bytes:
        """The end of an earlier run whose log has none after what the viewer saw."""
        verdict = self.store.verdict(rid)
        if verdict is not None:  # killed between the record and the seal
            return sse(None, "seal", json.dumps({"op": "seal", "verdict": verdict}))
        cut = row.get("outcome") in (None, "interrupted")
        return sse(None, "end", json.dumps({"op": "end", "word": "Interrupted" if cut else "Ended",
                                            "reason": "ferry restarted while this run ran" if cut else ""}))


def sse(seq: int | None, event: str, data: str) -> bytes:
    lines = [f"id: {seq}"] if seq is not None else []
    lines.append(f"event: {event}")
    lines += [f"data: {line}" for line in (data or "").split("\n")]
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _ux_group(kind: str) -> str:
    return {0: "bad", 1: "odd", 2: "later"}[_UX_RANK.get(kind, 1)]


# ---- pages ------------------------------------------------------------------------------------------

LIVE_CSS = """
#main{overflow-anchor:none}
.bar{position:sticky;top:0;z-index:5;background:#fff;border-bottom:1px solid #ddd;padding:.45rem 0 .5rem;margin:0 0 .6rem}
.bar .l1{font-size:1.05rem}.bar .l2{color:#333;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.bar .eta{color:#555;font-size:.9rem}.bar .wrong{font-size:.92rem}.bar .wrong a{margin-right:.4rem}
.prog{height:6px;background:#eee;border-radius:3px;margin:.3rem 0}.prog i{display:block;height:6px;background:#3b6fd6;border-radius:3px;transition:width .4s}
a.bad,.bad{color:#b00020;font-weight:600}a.warn{color:#9a5b00;font-weight:600}
.board{margin:.4rem 0}.crow{border:1px solid #e3e3e3;border-radius:6px;padding:.2rem .5rem;margin:.25rem 0}
.chips{display:flex;flex-wrap:wrap;gap:.3rem;margin:.3rem 0}
.chip{display:inline-block;border:1px solid #ccc;border-radius:5px;padding:.05rem .4rem;min-height:26px;line-height:24px;text-decoration:none;color:#1d1d1f;font-size:.9rem}
.chip.s-failed,.chip.s-unreachable{border-color:#b00020;border-left-width:4px}.chip.s-deferred,.chip.s-blocked{border-color:#9a5b00;border-left-width:4px}
.chip.s-changed{border-color:#b06000}.chip.s-running{border-style:dashed}
.chg{border-bottom:1px solid #eee;padding:.25rem 0;margin:0}.chg>summary{min-height:44px;display:flex;flex-wrap:wrap;align-items:center;gap:.3rem}
.chg.new{border-left:3px solid #3b6fd6;padding-left:.4rem}.cov{color:#555}
.ux{border-left:4px solid #b00020;padding:.2rem .6rem;margin:.4rem 0;background:#fff7f7}.ux.k-drift,.ux.k-outside{border-color:#b06000;background:#fffaf2}
.ux.k-deferred{border-color:#9a5b00;background:#fffcf2}.ux.k-unexpected{border-color:#b06000;background:#fffaf2}
pre.wrap{white-space:pre-wrap;word-break:break-word}
.tools{display:flex;flex-wrap:wrap;gap:.8rem;align-items:center;font-size:.92rem;margin:.3rem 0}
#pill{position:fixed;bottom:1rem;left:50%;transform:translateX(-50%);z-index:6;border-radius:20px;border:1px solid #3b6fd6;background:#3b6fd6;color:#fff;padding:.5rem 1rem;font:inherit}
.sr{position:absolute;left:-9999px;width:1px;height:1px;overflow:hidden}
.card{border:1px solid #ddd;border-radius:6px;padding:.8rem 1rem;margin:1rem 0}
.hdr code{word-break:break-all}
@media (max-width:600px){body{padding:.5rem .7rem}.hdr td{display:block;border:0;padding:.1rem 0;overflow-wrap:anywhere}.hdr tr{display:block;border-bottom:1px solid #eee;padding:.2rem 0}
table:not(.hdr){display:block;max-width:100%;overflow-x:auto}}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important;scroll-behavior:auto!important}}
"""


def _details_rows(run: LiveRun, base: str) -> str:
    meta = run.meta
    from urllib.parse import urlencode
    change = meta.get("change")
    idx = f'{base}/runs?{urlencode({"repo": meta.get("repo") or "", "change": change if change is not None else ""})}'
    rows = [("Run", f'<code>{_e(run.id)}</code> · <a href="{_e(idx)}">all runs for this change</a>'),
            ("Action", _e(meta.get("action"))), ("Repository", _e(meta.get("repo"))),
            ("Change", _e(f"#{change}" if change is not None else "")),
            ("Commit", f'<code>{_e(meta.get("sha"))}</code>'), ("Inventory", _e(meta.get("inventory"))),
            ("Scope", _e(meta.get("scope"))), ("Triggered by", _e(meta.get("user"))),
            ("Started", _e(time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(run.started)))),
            ("Estimate", _e(f'usually {meta["eta"]["usually"]}: the middle half of the last {meta["eta"]["runs"]} runs '
                            f'of this action, inventory and scope' if meta.get("eta") else
                            f"none: fewer than {ETA_MIN_RUNS} earlier runs of this action, inventory and scope")),
            ("sha256", "pending: the record is sealed when the run ends")]
    return "<table class=hdr>" + "".join(f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in rows) + "</table>"


def render_live_page(run: LiveRun, base: str, page, job=None) -> str:
    """The page of a run still going: the same sections as its audit page, filling in. `page`: the
    audit page wrapper (audit._page). `job`: the JobPage it is shown on (#198), whose end comes after the run's."""
    of = back = ""
    if job is not None:
        from .job_page import what
        of = f' data-job="{_e(job.id)}"'
        if len(job.state["invs"]) > 1:
            back = f'<p id=overview>Part of <a href="{_e(base)}/runs/job/{_e(job.id)}">{_e(what(job))}</a></p>'
    with run._lock:
        now = run.hub.clock()
        m = run.model
        seq = run.seq
        items = {"bad": [], "odd": [], "later": []}
        for iid, item in m.items.items():
            items[_ux_group(item["kind"])].append(render_item(iid, item, m))
        changes = []
        for ch in m.changes.values():
            row = render_change(ch, m)
            variants = "".join(render_variant(ch, fp, run.variant_text.get((ch.id, fp), ""))
                               for fp in ch.variants)
            changes.append(row.replace(f'<div id="chb-{ch.id}"></div>', f'<div id="chb-{ch.id}">{variants}</div>'))
        none = "" if m.items else "<p id=ux-none>Nothing so far.</p>"
        title = run._title()
        body = (f'<main id=main data-run="{_e(run.id)}"{of} data-seq="{seq}" data-base="{_e(base)}" data-live=1>'
                f'{render_bar(run, now)}{back}'
                f'<details id=details><summary>Run details</summary>{_details_rows(run, base)}</details>'
                f'<h2 id=rollup>Roll-up</h2>{so_far(m)}{render_board(m)}'
                f'<h3 id=unexpected>Unexpected</h3>{none}<div id=ux-bad>{"".join(items["bad"])}</div>'
                f'<div id=ux-odd>{"".join(items["odd"])}</div><div id=ux-later>{"".join(items["later"])}</div>'
                f'<h3 id=changes-h>Changes</h3>'
                f'<div class=tools><button type=button data-act=expand>Expand all</button>'
                f'<label><input type=checkbox id=follow> Follow new changes</label>'
                f'<label><input type=checkbox id=hold> Hold updates</label> <span id=held></span></div>'
                f'<div id=changes>{"".join(changes)}</div>'
                f'<h2 id=full-output>Full output</h2><p>Every host\'s task results, the raw events and '
                f'ansible-playbook\'s output are in the record when the run ends.</p>'
                f'<noscript><p class=card>This page is a snapshot of the run at load time: reload to update.</p></noscript>'
                f'<div id=sr class=sr aria-live=polite></div><button type=button id=pill hidden></button></main>'
                f'<script src="{_e(base)}/runs/live.js"></script>')
    return page(title, body)


def render_ended_page(row: dict, run: "LiveRun | None", base: str, page) -> str:
    """A run that ended without a record: refused after it started, an error, or ferry restarted."""
    word = (run.end_word if run is not None else "") or {"interrupted": "Interrupted"}.get(row.get("outcome"), "")
    reason = "ferry restarted while this run ran" if row.get("outcome") == "interrupted" else ""
    if not row.get("ended"):
        word, reason = "Interrupted", "this ferry process didn't start this run; it never finished here"
    title = f"ferry {row.get('action')}: {row.get('inventory')}"
    body = (f'<main id=main data-run="{_e(row["id"])}"><div id=bar class=bar><div class=l1><strong class=st>'
            f'{_e(word or "Ended")}</strong> · {_e(title)}</div></div><div class=card><p><strong>No record was sealed'
            f'</strong>{": " + _e(reason) if reason else "."}</p><p>Nothing in this run was recorded as an audit page, '
            f'so there is no hash. The change\'s comment says what to do next.</p></div></main>')
    return page(f"{word or 'Ended'}: {title}", body)
