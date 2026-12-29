"""Markdown for MR comments. Everything user-controlled or host-derived goes through the Redactor."""

from __future__ import annotations

import hashlib
import hmac
import json
import re

from . import __version__
from . import report as report_mod
from .results import RunResult
from .sanitize import Redactor
from .scope import Scope

MARKER_RE = re.compile(r"<!-- ferry:(plan|apply|apply_start|project_batch|lock|unlock) (\{.*?\}) -->", re.DOTALL)
# The one marker ferry trusts: the whole last line of a comment (#24).
LAST_LINE_MARKER_RE = re.compile(r"\A<!-- ferry:(plan|apply|apply_start|project_batch|lock|unlock) (\{[^\n]*\}) -->\Z")
ICON = {"ok": "✅", "changed": "🟡", "failed": "❌", "unreachable": "📵", "blocked": "⏸️", "deferred": "⏳",
        "excluded": "⏭️"}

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


# The plan record (the "plan" marker) and what an apply must understand of it (#116).
PLAN_VERSION = 1
# Feature -> the record's keys that hold it. Each makes an apply do less than the change's whole scope, so an
# applier that doesn't know one would do more than was planned.
PLAN_FEATURES = {
    "tags": ("tags", "skip_tags"),
    "limit": ("user_limit", "run_limit"),
    "deferred": ("deferred", "apply_limit"),
    "playbook": ("playbook",),
}
# Keys an applier may not know and still apply no more than was planned.
PLAN_FACTS = frozenset((
    "v", "inventory", "sha", "limit", "everything", "noop", "resolved_empty", "narrow", "behind", "config",
    "config_file", "ferry", "at", "clean", "counts", "killed_at_limit", "audit", "job", "end", "not_run",
    "stopped_by", "projects", "completed_projects", "not_run_projects", "needs", "mac"))
_FEATURE_RE = re.compile(r"\A[a-z0-9_-]{1,40}\Z")
_VERSION_RE = re.compile(r"\A[0-9A-Za-z.+-]{1,40}\Z")


def plan_needs(meta: dict) -> list[str]:
    """The features this plan uses. A key in neither table counts as a feature that no ferry knows, this one
    included: whoever adds a key has to say which it is, or its plans can't be applied."""
    feature = {key: name for name, keys in PLAN_FEATURES.items() for key in keys}
    return sorted({feature.get(key, key) for key in meta if key not in PLAN_FACTS})


def plan_problem(plan: dict) -> str | None:
    """Why this ferry can't apply that plan as it was planned, or None. A record without `needs` is from a
    ferry before the list, or uses no feature."""
    v, needs = plan.get("v", 1), plan.get("needs", [])
    if type(v) is not int or v < 1:
        return "latest plan's record can't be read: re-run the plan"
    if v > PLAN_VERSION:
        return (f"the latest plan's record has version {v}, and this ferry ({__version__}) reads up to "
                f"{PLAN_VERSION}: update ferry, or re-run the plan")
    if not isinstance(needs, list) or not all(isinstance(n, str) and _FEATURE_RE.match(n) for n in needs):
        return "latest plan's list of needed features can't be read: re-run the plan"
    unknown = [n for n in needs if n not in PLAN_FEATURES]
    if unknown:
        return (f"the latest plan uses {', '.join(f'`{n}`' for n in unknown[:10])}, which this ferry "
                f"({__version__}) doesn't know: update ferry, or re-run the plan")
    for n in needs:
        if not any(isinstance(plan.get(key), str) for key in PLAN_FEATURES[n]):
            return f"latest plan's `{n}` can't be read: re-run the plan"
    return None


def config_changed(plan: dict, file_digest: str) -> str:
    """The refusal of a plan that was made under another effective config (#81): who changed, ferry.yaml or ferry."""
    said = plan.get("config_file")
    if not isinstance(said, str) or not file_digest:  # 0.19.0 and older didn't note what the file said
        return "effective config changed since the plan (ferry.yaml or upgrade defaults): re-run the plan"
    if said != file_digest:
        return "ferry.yaml changed since the plan: re-run the plan"
    by = plan.get("ferry")
    by = by if isinstance(by, str) and _VERSION_RE.match(by) else "another version"
    return (f"ferry was updated since the plan (made by {by}, this is {__version__}) and reads the same "
            "ferry.yaml differently: re-run the plan")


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
    """The project identity and any partial task selection bound into this result."""
    chosen = ""
    if meta.get("playbook") is not None:
        chosen = (f"\n\n**Playbook:** {inline(red.text(str(meta['playbook'])))}. This result covers only this playbook. "
                  "The inventory gate covers all affected playbooks.")
    if not any(meta.get(k) is not None for k in ("tags", "skip_tags")):
        return chosen
    tags = _tags_code(meta["tags"], red) if meta.get("tags") is not None else "all (default)"
    skip = _tags_code(meta["skip_tags"], red) if meta.get("skip_tags") is not None else "none"
    return chosen + f"\n\n**Partial task selection:** tags: {tags}; skip-tags: {skip}. Apply uses exactly this selection."


def _trace_line(trace_id: str | None) -> str:
    """The comment footer's trace id (#134): ferry's OpenTelemetry trace of the job, when tracing is on."""
    if not trace_id or not all(c in "0123456789abcdef" for c in trace_id):
        return ""
    return f"\n\n<sub>trace `{trace_id}`</sub>"


def _excluded_line(excluded, red: Redactor) -> str:
    if not excluded:
        return ""
    names = ", ".join(inline(red.text(e)) for e in sorted(excluded)[:20])
    more = f" +{len(excluded) - 20} more" if len(excluded) > 20 else ""
    return (f"⏭️ {len(excluded)} host(s) excluded by the limit (not planned, and `/ferry apply` won't touch "
            f"them): {names}{more}")


def plan_comment(
    inventory: str, sha: str, scope: Scope, run: RunResult | None, meta: dict, red: Redactor,
    max_chars: int, job_url: str = "", apply_how: str = "run the manual `ferry:apply` job in this MR's pipeline",
    warnings: list[str] | tuple[str, ...] = (), marker_key: bytes | None = None,
    excluded: list[str] | tuple[str, ...] = (), trace_id: str | None = None,
    rep: "report_mod.Report | None" = None, report_link: str = "", budget: int | None = None,
    audit_link: str = "",
) -> str:
    """The plan comment (#146): verdict, Unexpected first, deduplicated changes, cohorts, scope, and a
    link to the full report when one was published. `budget`: the comment's size target (defaults to
    max_chars); the trusted marker on the last line is never cut."""
    head = f"### ferry plan: `{inventory}` @ `{sha[:8]}`" + task_selection(meta, red)
    why = report_mod.why_unclean(run, red) if run is not None else None
    if why:
        head += f"\n\n{'⏱️' if report_mod.cut_off(run) is not None else '⚠️'} {why}"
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
    needs = plan_needs(meta)
    tail = foot + "\n\n" + marker("plan", {**meta, "needs": needs} if needs else meta, marker_key)
    limit = meta.get("user_limit")
    limit_md = f", limited to {_limit_code(limit, red)}" if isinstance(limit, str) else ""
    if run is None:
        room = max(max_chars - len(head) - len(tail) - 200, 2000)
        scope_block = _scope_block(scope, red, budget=room // 5, limit=limit if isinstance(limit, str) else None)
        body = "Nothing to plan: no host is affected by this change."
        return _bounded("\n\n".join([head, scope_block, body]), tail, max_chars)
    if rep is None:
        rep = report_mod.build(run, scope, [], red)
    excl = [e for e in excluded if e not in run.hosts]
    if excl:
        head += "\n\n" + _excluded_line(excl, red)
    if run.rc not in (0, 2) and not run.hosts:
        what = "No host had answered yet" if run.timed_out else "ansible-playbook failed before any host ran"
        head += f"\n\n{what}:\n\n" + _fence((red.text(run.log_tail) or "")[-2000:])
    scope_md = report_mod.scope_line(scope, red, limit_md)
    limit_chars = min(budget or max_chars, max_chars)
    body = report_mod.comment(rep, head, "", limit_chars - len(tail), red, scope_md, report_link, "plan", audit_link)
    return _bounded(body, tail, max_chars)


def _bounded(text: str, tail: str, max_chars: int) -> str:
    """text + tail within max_chars; the tail (with the marker) is never cut."""
    if len(text) + len(tail) <= max_chars:
        return text + tail
    note = "\n\n_… cut here (comment size limit)._"
    return text[: max(max_chars - len(tail) - len(note), 0)] + note + tail


def apply_comment(inventory: str, sha: str, run: RunResult, meta: dict, red: Redactor, max_chars: int,
                  job_url: str = "", marker_key: bytes | None = None, trace_id: str | None = None,
                  rep: "report_mod.Report | None" = None, report_link: str = "", budget: int | None = None,
                  scope: Scope | None = None, audit_link: str = "", inventory_block: str | None = None) -> str:
    ok = run.clean
    unsaved = meta.get("unsaved")  # hosts, or None: all was saved
    word = ("❌ apply had failures" if not ok else "✅ applied" if unsaved is None else
            UNSAVED_WORD)
    head = f"### ferry apply: `{inventory}` @ `{sha[:8]}` {word}"
    if inventory_block:
        head += "\n\n⚠️ " + neutralize(red.text(inventory_block))
    if unsaved is not None:
        head += "\n\n⚠️ " + unsaved_text(inventory, unsaved, red)
    head += task_selection(meta, red)
    if isinstance(meta.get("user_limit"), str):
        head += f"\n\nLimited to {_limit_code(meta['user_limit'], red)}, as planned."
    skipped = meta.get("skipped_deferred") or []
    if skipped:
        names = ", ".join(inline(red.text(h)) for h in skipped[:20])
        head += (f"\n\n⏳ Skipped {len(skipped)} host(s) the plan deferred: {names}. "
                 "Plan again once they're free to apply them.")
    if meta.get("playbook") and (skipped or meta.get("deferred")):
        deferred = sorted(set(skipped) | set(meta.get("deferred") or {}))
        names = ", ".join(inline(red.text(host)) for host in deferred)
        needs_plan = skipped or any(key in meta for key in ("user_limit", "tags", "skip_tags"))
        recovery = ("make a new plan once they are free" if needs_plan else
                    "apply it again once they're free, or plan it again")
        head += (f"\n\nDeferred hosts for this project: {names}. The inventory gate stays closed; "
                 f"{recovery}, without --limit, --tags or --skip-tags, before merging. "
                 "Named projects have no catch-up.")
    tail = ""
    if job_url:
        tail += f"\n\n[apply job]({job_url})"
    tail += "\n\nThe inventory lock stays with this MR until it is merged or closed."
    tail += _trace_line(trace_id)
    tail += f"\n\n{marker('apply', meta, marker_key)}"
    if rep is None:
        rep = report_mod.build(run, scope, [], red)
    limit_chars = min(budget or max_chars, max_chars)
    body = report_mod.comment(rep, head, "", limit_chars - len(tail), red, "", report_link, "apply", audit_link)
    return _bounded(body, tail, max_chars)


UNSAVED_WORD = "⚠️ applied, but not all of it was saved"


def unsaved_text(inventory: str, hosts: list[str], red: Redactor) -> str:
    names = ", ".join(f"`{inline(red.text(h))}`" for h in hosts[:200])
    names += f" and {len(hosts) - 200} more" if len(hosts) > 200 else ""
    missed = f" After a merge it may not catch up {len(hosts)} host(s): {names}." if hosts else ""
    return ("**Not saved.** Ansible ran, but ferry couldn't write to its state file what it needs to catch "
            f"up deferred hosts.{missed} Before you merge: mend the file (the service log has the reason; a full "
            f"disk, for example), then comment `/ferry apply {inventory}` again. That saves it.")


def refusal_comment(action: str, inventory: str, sha: str, reasons: list[str], red: Redactor) -> str:
    items = "\n".join(f"- {neutralize(red.text(r))}" for r in reasons)
    return f"### ferry {action}: `{inventory}` @ `{sha[:8]}` refused\n\n{items}"


_ACK_STATE = {"queued": "⏳", "running": "⚙️", "done": "☑️", "skipped": "⏭️", "stopped": "⚠️"}
_NAME_RE = re.compile(r"\A[A-Za-z0-9_.-]{1,100}\Z")


def ack_comment(action: str, inventory: str | None, sha: str, state: str, job_id: int | None,
                note: str = "", limit: str | None = None,
                tags: str | None = None, skip_tags: str | None = None, playbook: str | None = None) -> str:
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
    if playbook is not None:
        what += f" --playbook {inline(playbook)}"
    job = f" (job {int(job_id)})" if job_id else ""
    return f"{_ACK_STATE.get(state, '')} {what} {state}{job}" + (f"\n\n{note}" if note else "")


_ACK_RE = re.compile("(" + "|".join(_ACK_STATE.values()) + r") \*\*ferry [a-z]+\*\*")


def ack_state(body: str) -> str | None:
    """The state an ack comment shows (a key of _ACK_STATE), or None if the comment isn't an ack (any more)."""
    m = _ACK_RE.match(body or "")
    return next(s for s, icon in _ACK_STATE.items() if icon == m.group(1)) if m else None


HELP = """### ferry commands

- `/ferry plan [inventory] [--sha COMMIT] [--limit PATTERN] [--tags LIST] [--skip-tags LIST] [-p NAME]`: check-mode run of this change (needs
  write access). Without a project name, plan affected automatic projects.
  `--limit` takes an Ansible host pattern, e.g. `--limit 'all:!HOST'` to leave out a host that is
  down on purpose; the hosts it leaves out are listed as excluded.
  `--tags` selects tasks; `--skip-tags` skips tasks (comma-separated tag names).
- `/ferry apply [inventory] [--sha COMMIT] [-p NAME]`: apply reviewed plans once approved, with
  exactly each plan's playbook, limit, tags and skip-tags (to change selection, plan again).
  Without a project name, select all affected automatic projects and manual projects with trusted
  current-head plans. Omitted manual projects keep the inventory apply gate closed.

`-p` / `--playbook NAME` selects one configured project by name on plan or apply, never a path.
- `/ferry unlock [inventory]`: release the inventory lock this change holds, so another change can
  plan. The plan on this change can't be applied after that: plan it again first.
- `/ferry release INVENTORY CODE REASON`: after checking remote tasks have ended, release a cut-off
  apply's inventory block (human account with inventory apply access; recorded job limit must pass).
- `/ferry help`: this list.

Only comments that start with `/ferry` are read; the command is the first line."""


def help_comment(bad: str | None = None) -> str:
    if bad is None:
        return HELP
    return f"ferry didn't understand that command: {inline(bad[:80])}\n\n{HELP}"


def unlock_comment(inventory: str, user: str, at: float, key: bytes | None = None, stamp: dict | None = None) -> str:
    # inventory and user are command-parsed names ([A-Za-z0-9_.-]) and a code-host login.
    body = (f"### ferry unlock: `{inventory}`\n\n@{inline(user)} released the lock on "
            f"`{inventory}`; another change can plan it now. The plan on this change no "
            f"longer applies: run `/ferry plan` again before `/ferry apply`.")
    return body + "\n\n" + marker("unlock", {"v": 1, "inventory": inventory, "user": user, "at": at,
                                               **(stamp or {})}, key)
