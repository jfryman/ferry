"""Markdown for MR comments. Everything user-controlled or host-derived goes through the Redactor."""

from __future__ import annotations

import hashlib
import hmac
import json
import re

from .results import RunResult, diff_paths, render_diff
from .sanitize import MASK, Redactor
from .scope import Scope

MARKER_RE = re.compile(r"<!-- ferry:(plan|apply|lock|unlock) (\{.*?\}) -->", re.DOTALL)
# The one marker ferry trusts: the whole last line of a comment (#24).
LAST_LINE_MARKER_RE = re.compile(r"\A<!-- ferry:(plan|apply|lock|unlock) (\{[^\n]*\}) -->\Z")
ICON = {"ok": "✅", "changed": "🟡", "failed": "❌", "unreachable": "📵", "blocked": "⏸️", "excluded": "⏭️"}

# Characters that are markup in GitHub/GitLab markdown or HTML, as numeric entities. Applied to
# PR- and host-controlled text outside code fences, so a task name can't close ferry's <details>,
# fake a verdict line, link somewhere or mention people.
_INLINE_ESCAPES = {c: f"&#{ord(c)};" for c in "&<>`*_[]()~#|\\!@:"}


def inline(text: str | None) -> str:
    """Untrusted text for use outside code fences: rendered literally, on one line."""
    s = " ".join(str(text or "").split())
    return "".join(_INLINE_ESCAPES.get(c, c) for c in s)


def _mac(kind: str, data: dict, key: bytes) -> str:
    blob = json.dumps({"kind": kind, **{k: v for k, v in data.items() if k != "mac"}}, sort_keys=True)
    return hmac.new(key, blob.encode(), hashlib.sha256).hexdigest()


def marker(kind: str, data: dict, key: bytes | None = None) -> str:
    """The hidden marker ferry reads back. With a key (the service), it carries an HMAC that only
    the service can make, so a marker copied or forged into a comment never counts."""
    if key is not None:
        data = {**data, "mac": _mac(kind, data, key)}
    return f"<!-- ferry:{kind} {json.dumps(data, sort_keys=True)} -->"


def trusted_marker(body: str, key: bytes | None = None) -> tuple[str, dict] | None:
    """The marker on the last line of a comment ferry posted, if it is the whole line (and, with a
    key, correctly signed). Markers anywhere else in a comment are PR- or host-controlled text."""
    lines = (body or "").rstrip().splitlines()
    if not lines:
        return None
    m = LAST_LINE_MARKER_RE.match(lines[-1])
    if not m:
        return None
    try:
        data = json.loads(m.group(2))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if key is not None:
        mac = data.get("mac")
        if not isinstance(mac, str) or not hmac.compare_digest(mac, _mac(m.group(1), data, key)):
            return None
    return m.group(1), data


def neutralize(text: str) -> str:
    """No HTML comment can start or end inside text ferry didn't write (code fences included)."""
    return text.replace("<!--", "<!\u200b--").replace("-->", "--\u200b>")


def parse_markers(body: str) -> list[tuple[str, dict]]:
    out = []
    for kind, blob in MARKER_RE.findall(body or ""):
        try:
            out.append((kind, json.loads(blob)))
        except ValueError:
            continue
    return out


def _fence(text: str, lang: str = "") -> str:
    text = neutralize(text)
    ticks = "```"
    while ticks in text:
        ticks += "`"
    return f"{ticks}{lang}\n{text.rstrip()}\n{ticks}"


_ORDER = {"failed": 0, "unreachable": 1, "blocked": 2, "changed": 3, "ok": 4}


def _host_table(run: RunResult, budget: int = 1 << 30, excluded: list[str] | tuple[str, ...] = ()) -> str:
    excluded = [e for e in excluded if e not in run.hosts]
    if not run.hosts and not excluded:
        return "_No hosts matched._"
    rows = ["| host | state | changed | failed |", "|---|---|---|---|"]
    used = sum(len(r) + 1 for r in rows)
    # Worst first, so a cut table still shows what went wrong; hosts the limit left out last (#102).
    names = sorted(run.hosts, key=lambda n: (_ORDER.get(run.hosts[n].state, 5), n)) + sorted(excluded)
    for i, name in enumerate(names):
        if name in run.hosts:
            h = run.hosts[name]
            state = h.state + (f" ({inline(h.blocked)})" if h.blocked else "")
            row = f"| {inline(name)} | {ICON.get(h.state, '')} {state} | {h.changed} | {h.failed} |"
        else:
            row = f"| {inline(name)} | {ICON['excluded']} excluded (limit) | – | – |"
        if used + len(row) + 1 > budget - 80:
            rest = len(names) - i
            rows.append(f"\n_{rest} more host(s) not listed (comment size limit)._")
            break
        used += len(row) + 1
        rows.append(row)
    return "\n".join(rows)


def _changes(run: RunResult, red: Redactor, budget: int) -> str:
    parts = []
    used = 0
    omitted = 0
    for c in run.changes:
        title = f"{c.host}: {c.task}" + (f" ({c.role})" if c.role else "")
        if c.status == "changed":
            if c.no_log:
                body = "_no_log task: changed, details hidden._"
            else:
                diffs = []
                for d in c.diffs:
                    paths = diff_paths(d)
                    if any(red.sensitive_path(p) for p in paths):
                        diffs.append(f"{', '.join(paths)}: {MASK} (sensitive path, diff hidden)")
                        continue
                    text = render_diff(d)
                    if text:
                        diffs.append(red.text(text))
                body = _fence("\n".join(diffs), "diff") if diffs else "_changed (no diff reported by the module)_"
        elif c.status == "blocked":
            body = f"Host refused changes: {inline(red.text(c.msg or ''))}"
        else:
            msg = "_details hidden (no_log)_" if c.no_log else _fence(red.text(str(c.msg or "")) or "")
            body = f"**{c.status}**\n\n{msg}"
        block = f"<details><summary>{ICON.get(c.status, '')} {inline(red.text(title))}</summary>\n\n{body}\n\n</details>"
        if used + len(block) > budget:
            omitted += 1
            continue
        used += len(block)
        parts.append(block)
    if omitted:
        parts.append(f"_{omitted} more task results omitted (comment size limit); see the CI job log._")
    return "\n".join(parts) if parts else "_No changes._"


def _limit_code(limit: str, red: Redactor) -> str:
    """A `--limit` pattern (#102) for a comment: a code span when it passed limits.problem() (no
    backtick, `<` or space can be in it) and the redactor leaves it alone, else escaped text."""
    from .limits import code, problem
    shown = red.text(limit)
    return code(shown) if shown == limit and problem(limit) is None else inline(shown)


def _scope_block(scope: Scope, red: Redactor, budget: int = 1 << 30, limit: str | None = None) -> str:
    lines, used = [], 0
    for i, (f, why) in enumerate(scope.reasons):
        line = f"- {inline(red.text(f))}: {inline(red.text(why))}"
        if used + len(line) + 1 > budget:
            lines.append(f"- _{len(scope.reasons) - i} more file(s) not listed (comment size limit)_")
            break
        used += len(line) + 1
        lines.append(line)
    desc = inline(red.text(scope.describe()))
    if len(desc) > max(budget // 4, 200):
        desc = desc[: max(budget // 4, 200)] + " … (cut)"
    if limit is not None:
        desc += f", limited to {_limit_code(limit, red)}"
    return (
        f"**Scope:** {desc}\n\n<details><summary>why</summary>\n\n"
        + ("\n".join(lines) or "_no changed files_")
        + "\n\n</details>"
    )


def _tags_code(value: str, red: Redactor) -> str:
    from .run_tags import validate_tags
    shown = red.text(value)
    try:
        validate_tags(value)
    except ValueError:
        return inline(shown)
    return f"`{shown}`" if shown == value else inline(shown)


def task_selection(meta: dict, red: Redactor) -> str:
    if not any(meta.get(k) is not None for k in ("tags", "skip_tags")):
        return ""
    tags = _tags_code(meta["tags"], red) if meta.get("tags") is not None else "all (default)"
    skip = _tags_code(meta["skip_tags"], red) if meta.get("skip_tags") is not None else "none"
    return f"\n\n**Partial task selection:** tags: {tags}; skip-tags: {skip}. Apply uses exactly this selection."


def _trace_line(trace_id: str | None) -> str:
    """The comment footer's trace id (#134): ferry's OpenTelemetry trace of the job, when tracing is on."""
    if not trace_id or not all(c in "0123456789abcdef" for c in trace_id):
        return ""
    return f"\n\n<sub>trace `{trace_id}`</sub>"


def plan_comment(
    inventory: str, sha: str, scope: Scope, run: RunResult | None, meta: dict, red: Redactor,
    max_chars: int, job_url: str = "", apply_how: str = "run the manual `ferry:apply` job in this MR's pipeline",
    warnings: list[str] | tuple[str, ...] = (), marker_key: bytes | None = None,
    excluded: list[str] | tuple[str, ...] = (), trace_id: str | None = None,
) -> str:
    head = f"### ferry plan: `{inventory}` @ `{sha[:8]}`" + task_selection(meta, red)
    for w in warnings:
        head += f"\n\n> ⚠️ {neutralize(red.text(w))}"
    foot = (
        f"\n\n---\nApply: {apply_how}. It re-checks that this "
        "plan is for the MR head commit, is clean and recent, that the MR is approved and mergeable, and "
        "that this MR holds the inventory lock."
    )
    if job_url:
        foot += f" [plan job]({job_url})"
    foot += _trace_line(trace_id)
    tail = foot + "\n\n" + marker("plan", meta, marker_key)
    # The whole comment stays under max_chars (#24): the scope list, the host table and the task
    # results each get a share of what's left, and say what they left out.
    room = max(max_chars - len(head) - len(tail) - 200, 2000)
    limit = meta.get("user_limit")
    scope_block = _scope_block(scope, red, budget=room // 5, limit=limit if isinstance(limit, str) else None)
    room -= len(scope_block)
    if run is None:
        body = "Nothing to plan: no host is affected by this change."
    else:
        t = run.totals()
        verdict = "✅ plan is clean" if run.clean else "❌ plan is **not** clean (apply will be refused)"
        summary = (f"{verdict}: {t['changed']} host(s) would change, {t['ok']} unchanged, "
                   f"{t['failed']} failed, {t['unreachable']} unreachable, {t['blocked']} blocked")
        excl = [e for e in excluded if e not in run.hosts]
        summary += (f"; {len(excl)} excluded by the limit (not planned, and `/ferry apply` won't touch them)."
                    if excl else ".")
        table = _host_table(run, budget=room // 3, excluded=excl)
        body = summary + "\n\n" + table + "\n\n"
        extra = ""
        if run.rc not in (0, 2) and not run.hosts:
            extra = "\n\nansible-playbook failed before any host ran:\n\n" + _fence((red.text(run.log_tail) or "")[-2000:])
        body += _changes(run, red, budget=max(room - len(body) - len(extra) - 200, 500)) + extra
    return _bounded("\n\n".join([head, scope_block, body]), tail, max_chars)


def _bounded(text: str, tail: str, max_chars: int) -> str:
    """text + tail within max_chars; the tail (with the marker) is never cut."""
    if len(text) + len(tail) <= max_chars:
        return text + tail
    note = "\n\n_… cut here (comment size limit)._"
    return text[: max(max_chars - len(tail) - len(note), 0)] + note + tail


def apply_comment(inventory: str, sha: str, run: RunResult, meta: dict, red: Redactor, max_chars: int,
                  job_url: str = "", marker_key: bytes | None = None, trace_id: str | None = None) -> str:
    t = run.totals()
    ok = run.clean
    head = f"### ferry apply: `{inventory}` @ `{sha[:8]}` {'✅ applied' if ok else '❌ apply had failures'}"
    head += task_selection(meta, red)
    if isinstance(meta.get("user_limit"), str):
        head += f"\n\nLimited to {_limit_code(meta['user_limit'], red)}, as planned."
    tail = ""
    if job_url:
        tail += f"\n\n[apply job]({job_url})"
    tail += "\n\nThe inventory lock stays with this MR until it is merged or closed."
    tail += _trace_line(trace_id)
    tail += f"\n\n{marker('apply', meta, marker_key)}"
    room = max(max_chars - len(head) - len(tail) - 200, 2000)
    summary = (f"{t['changed']} host(s) changed, {t['ok']} unchanged, {t['failed']} failed, "
               f"{t['unreachable']} unreachable, {t['blocked']} blocked.")
    table = _host_table(run, budget=room // 3)
    body = summary + "\n\n" + table + "\n\n"
    body += _changes(run, red, budget=max(room - len(body) - 200, 500))
    return _bounded(f"{head}\n\n{body}", tail, max_chars)


def refusal_comment(action: str, inventory: str, sha: str, reasons: list[str], red: Redactor) -> str:
    items = "\n".join(f"- {neutralize(red.text(r))}" for r in reasons)
    return f"### ferry {action}: `{inventory}` @ `{sha[:8]}` refused\n\n{items}"


_ACK_STATE = {"queued": "⏳", "running": "⚙️", "done": "☑️", "skipped": "⏭️", "stopped": "⚠️"}
_NAME_RE = re.compile(r"\A[A-Za-z0-9_.-]{1,100}\Z")


def ack_comment(action: str, inventory: str | None, sha: str, state: str, job_id: int | None,
                note: str = "", limit: str | None = None,
                tags: str | None = None, skip_tags: str | None = None) -> str:
    """The comment ferry posts as soon as it queues a job and edits as the job goes (#89). It carries no
    marker: the result that replaces it does. `inventory` is a command-parsed name or None (all of
    them); `note` is ferry's own text."""
    what = f"**ferry {action}**"
    if inventory and _NAME_RE.match(inventory):
        what += f": `{inventory}`"
    if sha and re.fullmatch(r"[0-9a-fA-F]{7,64}", sha):
        what += f" @ `{sha[:8]}`"
    if limit is not None:
        from .limits import code, problem
        if problem(limit) is None:
            what += f" --limit {code(limit)}"
    for flag, value in (("--tags", tags), ("--skip-tags", skip_tags)):
        if value is not None:
            from .run_tags import validate_tags
            try:
                validate_tags(value)
                shown = f"`{value}`"
            except ValueError:
                shown = inline(value)
            what += f" {flag} {shown}"
    job = f" (job {int(job_id)})" if job_id else ""
    return f"{_ACK_STATE.get(state, '')} {what} {state}{job}" + (f"\n\n{note}" if note else "")


HELP = """### ferry commands

- `/ferry plan [inventory] [--sha COMMIT] [--limit PATTERN] [--tags LIST] [--skip-tags LIST]`: check-mode run of this change (needs
  write access). `--limit` takes an Ansible host pattern, e.g. `--limit 'all:!HOST'` to leave out a
  host that is down on purpose; the hosts it leaves out are listed as excluded.
  `--tags` selects tasks; `--skip-tags` skips tasks (comma-separated tag names).
- `/ferry apply [inventory] [--sha COMMIT]`: apply the latest clean plan, once it's approved, with
  exactly that plan's limit, tags and skip-tags (to change selection, plan again).
- `/ferry unlock [inventory]`: release the inventory lock this change holds, so another change can
  plan. The plan on this change can't be applied after that: plan it again first.
- `/ferry help`: this list.

Only comments that start with `/ferry` are read; the command is the first line."""


def help_comment(bad: str | None = None) -> str:
    if bad is None:
        return HELP
    return f"ferry didn't understand that command: {inline(bad[:80])}\n\n{HELP}"


def unlock_comment(inventory: str, user: str, at: float, key: bytes | None = None) -> str:
    # inventory and user are command-parsed names ([A-Za-z0-9_.-]) and a code-host login.
    body = (f"### ferry unlock: `{inventory}`\n\n@{inline(user)} released the lock on "
            f"`{inventory}`; another change can plan it now. The plan on this change no "
            f"longer applies: run `/ferry plan` again before `/ferry apply`.")
    return body + "\n\n" + marker("unlock", {"v": 1, "inventory": inventory, "user": user, "at": at}, key)
