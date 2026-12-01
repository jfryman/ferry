"""`/ferry plan --limit PATTERN` (#102): an Ansible host pattern that narrows a change's plan.

The pattern comes from a comment, so ferry checks its characters first and then lets Ansible itself
resolve it, in the job's runner (the executor under `ferry serve`), against the change's inventory:
the inventory may be a script or a plugin, and only the runner may execute what a change ships.

What gets recorded and applied is not the pattern but the run limit built from it: the scope's own
patterns with the excluded hosts taken out (or, when that is shorter, the remaining hosts by name).
The plan marker carries it, and `/ferry apply` passes exactly that string to ansible-playbook.
"""

from __future__ import annotations

import json
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .runner import PLAYBOOK_DIR, RunRequest

MAX_LEN = 256
# Ansible pattern syntax: names, groups, `:`/`,` separators, `!` and `&`, wildcards, `[a:b]` ranges
# and `~regex`. Not `@` (a limit file: it would read a file on the runner), nor `{`, `}`, `%` and `#`
# (templates, comments), quotes, backticks, `<`/`>` or whitespace. Rendered in a code span as is.
_ALLOWED = re.compile(r"\A[A-Za-z0-9_.:,!&*?~\[\]^$()|+=/\\-]+\Z")
# A host name ferry writes into a run limit itself.
_HOST = re.compile(r"\A[A-Za-z0-9_.:-]+\Z")
RESOLVE_TASK = "ferry_resolve_limit"
RESOLVE_PLAYBOOK = PLAYBOOK_DIR / "resolve_limit.yml"


def unquote(value: str | None) -> str | None:
    """The pattern as typed after `--limit`, without one pair of surrounding quotes."""
    if value is None:
        return None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def problem(pattern: str | None) -> str | None:
    """Why `pattern` can't be a ferry limit, or None. Only the characters: Ansible checks the rest."""
    if pattern is None:
        return None
    if not isinstance(pattern, str):
        return "the limit must be a string"
    if not pattern:
        return "the limit is empty"
    if len(pattern) > MAX_LEN:
        return f"the limit is longer than {MAX_LEN} characters"
    if pattern.startswith("-"):
        return "the limit can't start with `-`"
    if not _ALLOWED.match(pattern):
        return ("the limit may only use letters, digits and `_ . : , ! & * ? ~ [ ] ^ $ ( ) | + = / \\ -` "
                "(no `@` limit files, no templates, no spaces)")
    return None


def code(pattern: str) -> str:
    """The pattern for a comment: a code span. Only patterns that passed problem() get here, and
    those have no backtick, `<` or newline, so it can't leave the span."""
    if problem(pattern) is not None:  # never expected; fall back to fully escaped text
        from .render import inline
        return inline(pattern)
    return f"`{pattern}`"


@dataclass
class Resolved:
    pattern: str
    hosts: list[str] = field(default_factory=list)  # in the plan's scope and matched by the pattern
    excluded: list[str] = field(default_factory=list)  # in the plan's scope, not matched
    run_limit: str = ""  # what ansible-playbook gets as --limit for this plan and its apply
    refusal: str | None = None


def run_limit(scope_patterns: list[str] | None, hosts: list[str], excluded: list[str]) -> str:
    """The --limit for a limited plan: the scope minus the excluded hosts, or the hosts by name,
    whichever is shorter. Comma-separated, so colons in names and ranges stay intact."""
    base = sorted(scope_patterns) if scope_patterns else ["all"]
    minus = ",".join(base + [f"!{h}" for h in sorted(excluded)])
    named = ",".join(sorted(hosts))
    return named if len(named) < len(minus) else minus


def resolve(runner, inventory_path: str, pattern: str, scope_patterns: list[str] | None,
            inventory_name: str) -> Resolved:
    """Resolve `pattern` and the scope with Ansible's own host-pattern parser, in `runner`."""
    out = Resolved(pattern)
    scope_pattern = ",".join(sorted(scope_patterns)) if scope_patterns else "all"
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump({"ferry_limit": pattern, "ferry_scope": scope_pattern}, fh)
        vars_file = fh.name
    try:
        run = runner.run(RunRequest(str(RESOLVE_PLAYBOOK), inventory_path, None, check=True, diff=False,
                                    extra_vars_file=vars_file))
    finally:
        Path(vars_file).unlink(missing_ok=True)
    value = run.values.get(RESOLVE_TASK)
    if run.rc != 0 or not isinstance(value, dict):
        out.refusal = (f"ferry couldn't resolve the limit {code(pattern)} with Ansible (ansible-playbook "
                       f"exited {run.rc}); see the service log")
        return out
    matched = {str(h) for h in value.get("limit") or []}
    scope = {str(h) for h in value.get("scope") or []}
    if not matched:
        out.refusal = (f"the limit {code(pattern)} matches no host in inventory `{inventory_name}` (or isn't "
                       "a valid Ansible pattern): nothing was planned")
        return out
    out.hosts = sorted(scope & matched)
    out.excluded = sorted(scope - matched)
    if not out.hosts:
        out.refusal = (f"the limit {code(pattern)} matches none of the hosts this change affects in "
                       f"`{inventory_name}`: nothing was planned")
        return out
    bad = [h for h in out.hosts + out.excluded if not _HOST.match(h)]
    if bad:
        out.refusal = (f"ferry can't build a limit from host name(s) with unusual characters "
                       f"({len(bad)}); plan without `--limit`")
        return out
    out.run_limit = run_limit(scope_patterns, out.hosts, out.excluded)
    return out


def validate_hosts(value):
    """Bounded, client-asserted resolution; host identities stay out of /jobs."""
    if (not isinstance(value, list) or not value or len(value) > 10000
            or any(not isinstance(h, str) or len(h) > 256 or not _HOST.fullmatch(h) for h in value)
            or value != sorted(set(value))):
        raise ValueError('invalid resolved limit hosts')
    return value
