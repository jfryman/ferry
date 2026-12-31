# ferry_events: write one JSON line per task result to $FERRY_EVENTS_FILE.
#
# An aggregate callback, so the normal stdout callback still prints the human log in CI.
# Ansible hands callbacks a clean copy of each result: for no_log tasks that copy is already
# censored (no diff, no output). We additionally drop diff/msg whenever the result says it was
# censored, so a no_log task can only ever show up as "changed".
#
# Every line carries `t` (epoch seconds), and play and task starts are their own lines: the service
# turns them into trace spans (ferry/tracing.py).
#
# Of a task's arguments only those listed in _ASKED are written, for changed tasks. The choice is made
# here, inside the Ansible process, so that no other argument reaches a record, a comment or the store.
from __future__ import annotations

DOCUMENTATION = """
    name: ferry_events
    type: aggregate
    short_description: structured task results for ferry
    description: Writes JSON lines (task results and final stats) to the file named by FERRY_EVENTS_FILE.
    requirements:
      - enable in configuration (ferry does this itself via ANSIBLE_CALLBACKS_ENABLED)
"""

import json
import os
import re
import shlex
import time

from ansible import context
from ansible.plugins.callback import CallbackBase


def _res(result):
    # ansible-core >= 2.19 exposes .result; older versions only ._result.
    for attr in ("result", "_result"):
        value = getattr(result, attr, None)
        if isinstance(value, dict):
            return value
    return {}


def _host(result):
    host = getattr(result, "host", None) or getattr(result, "_host", None)
    return host.get_name() if host is not None else "?"


def _task(result):
    return getattr(result, "task", None) or getattr(result, "_task", None)


def _diffs(res):
    out = []
    diff = res.get("diff")
    if isinstance(diff, dict):
        out.append(diff)
    elif isinstance(diff, list):
        out.extend(d for d in diff if isinstance(d, dict))
    for item in res.get("results", []) or []:
        if isinstance(item, dict) and not item.get("censored"):
            out.extend(_diffs(item))
    return out


def _defer(res):
    facts = res.get("ansible_facts")
    if not isinstance(facts, dict):
        return None
    return facts.get(os.environ.get("FERRY_DEFER_FACT") or "ferry_defer")


def _target(task):
    """The file a task manages (its templated `dest` or `path` argument), so a diff can name the real
    target instead of the controller's temp copy of a template (#146). Absolute paths only."""
    args = getattr(task, "args", None)
    if not isinstance(args, dict):
        return None
    for key in ("dest", "path"):
        value = args.get(key)
        if isinstance(value, str) and value.startswith("/") and len(value) < 1024 and "\n" not in value:
            return value
    return None


# What a changed task was asked to do, for modules that often have no diff: module -> its arguments, each with
# its aliases. Never add one that can carry a secret (a mount's opts, a service's arguments, an environment).
_ASKED = {
    "apt": (("name", "package", "pkg"), ("deb",), ("state",), ("upgrade",), ("update_cache",)),
    "apt_repository": (("repo",), ("state",)),
    "cron": (("name",), ("state",)),
    "dnf": (("name", "pkg"), ("state",)),
    "get_url": (("url",), ("dest",)),
    "git": (("repo", "name"), ("dest",), ("version",)),
    "group": (("name",), ("state",)),
    "mount": (("src",), ("path", "name"), ("fstype",), ("state",)),
    "package": (("name",), ("state",)),
    "pip": (("name",), ("requirements",), ("virtualenv",), ("state",)),
    "service": (("name",), ("state",), ("enabled",)),
    "systemd": (("name", "service", "unit"), ("state",), ("enabled",), ("masked",), ("daemon_reload",)),
    "unarchive": (("src",), ("dest",)),
    "uri": (("method",), ("url",)),
    "user": (("name",), ("state",)),
}
_ASKED["systemd_service"] = _ASKED["systemd"]
_ASKED["yum"] = _ASKED["dnf"]
_COMMANDS = ("command", "shell", "script", "raw")
_NAMESPACES = ("", "ansible.builtin", "ansible.legacy", "ansible.posix")
_ONLY_IF_TRUE = ("daemon_reload", "update_cache")
_ADDRESSES = ("url", "repo", "src", "deb")  # always read as an address; other arguments when they contain "//"
_NO_LOG = "VALUE_SPECIFIED_IN_NO_LOG_PARAMETER"  # what Ansible writes for an argument its module marks no_log
_ASKED_MAX, _ASKED_ITEMS = 300, 20


def _address(word):
    """A URL without its user part, query and fragment. Any other word whole, or None when it has one of `@?#`: it
    could be an address with a secret, or a file's name, and cutting it would show it under a wrong name."""
    if re.fullmatch(r"git@[\w.-]+:[\w./~-]+", word):
        return word  # the usual form of a git remote; `git` is no secret
    if "//" not in word:
        return None if re.search(r"[@?#]", word) else word
    head, rest = re.match(r"((?:[\w+.-]+:)?//)?(.*)", word).groups()
    if head is None:  # a path with a double slash
        return None if re.search(r"[@?#]", word) else word
    kept = re.split(r"[?#]", rest)[0]
    if "@" in rest[len(kept):]:
        return None
    kept = re.sub(r"^[^/@]*@", "", kept)
    return None if "@" in kept else head + kept


def _shown(value, address=False):
    """An argument as one line, or None when there's nothing that can be shown."""
    if isinstance(value, bool):
        return "true" if value else "false"
    items = value if isinstance(value, (list, tuple)) else [value]
    out = []
    for item in items:
        if not isinstance(item, (str, int, float)):
            continue
        words = [_address(w) if address or "//" in w else w for w in str(item).split()]
        if None in words or _NO_LOG in str(item):
            return None
        out.append(" ".join(words))
    return ",".join(o for o in out if o) or None


def _host_only(url):
    """scheme://host of a URL that a task calls: a webhook's or a bot's address carries its secret in the path."""
    match = re.match(r"(\w+://)([^/\s]+)", _shown(url, address=True) or "")
    return "".join(match.groups()) + "/..." if match else None


def _program(args):
    """A command's program when it is an ordinary one, by name or from a system directory. Never its arguments:
    passwords there are common. Any other path is a value like the rest."""
    line = args.get("argv") or args.get("cmd") or args.get("_raw_params")
    try:
        words = [str(w) for w in line] if isinstance(line, (list, tuple)) else shlex.split(str(line or ""))
    except ValueError:
        return None
    ordinary = r"(/(usr/(local/)?)?s?bin/)?[a-z][a-z0-9._+-]{0,30}"
    return words[0] if words and re.fullmatch(ordinary, words[0]) else None


def _asked(task, res):
    """One line per changed item of a changed task, such as `get_url url=... dest=...`."""
    namespace, _, module = str(getattr(task, "action", None) or "").rpartition(".")
    if namespace not in _NAMESPACES or (module not in _ASKED and module not in _COMMANDS):
        return []
    out = []
    items = res.get("results")
    for item in items if isinstance(items, list) else [res]:
        if not isinstance(item, dict) or not item.get("changed") or item.get("censored") or item.get("_ansible_no_log"):
            continue
        invocation = item.get("invocation")
        args = invocation.get("module_args") if isinstance(invocation, dict) else None
        if not isinstance(args, dict):
            continue
        if module in _COMMANDS:
            words = [module, _program(args) or "", "(arguments not shown)"]
        else:
            words = [module]
            for names in _ASKED[module]:
                value = next((args[n] for n in names if args.get(n) not in (None, "", [])), None)
                if value is False and names[0] in _ONLY_IF_TRUE:
                    continue
                called = module == "uri" and names[0] == "url"
                text = _host_only(value) if called else _shown(value, address=names[0] in _ADDRESSES)
                if text is not None:
                    words.append(f"{names[0]}={text}")
            if len(words) == 1:
                continue
        line = " ".join(w for w in words if w)
        line = line if len(line) <= _ASKED_MAX else line[:_ASKED_MAX - 3] + "..."
        if line not in out:
            out.append(line)
    return out[:_ASKED_ITEMS] + ([f"and {len(out) - _ASKED_ITEMS} more"] if len(out) > _ASKED_ITEMS else [])


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "aggregate"
    CALLBACK_NAME = "ferry_events"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        path = os.environ.get("FERRY_EVENTS_FILE")
        self._fh = open(path, "a", encoding="utf-8") if path else None
        self._play = None
        self._grouped = set()  # hosts whose groups were already emitted (#146)

    def _emit(self, event):
        if self._fh is None:
            return
        event.setdefault("t", time.time())
        self._fh.write(json.dumps(event, default=str, sort_keys=True) + "\n")
        self._fh.flush()

    def v2_playbook_on_play_start(self, play):
        self._play = play.get_name()
        event = {"type": "play", "play": self._play}
        try:
            # The play's hosts after --limit (names only), so the live view knows who it waits on (#156).
            inventory = play.get_variable_manager()._inventory
            names = [h.get_name() for h in inventory.get_hosts(play.hosts)]
            event["hosts"], event["hosts_total"] = names[:5000], len(names)
            # The task filter in effect: --tags and --skip-tags, and also what ansible.cfg or the environment set.
            event["tags"], event["skip_tags"] = (sorted(context.CLIARGS.get(key) or ()) for key in ("tags", "skip_tags"))
        except Exception:  # noqa: BLE001 - never break a run over a report detail
            pass
        self._emit(event)

    def _task_start(self, task, handler):
        role = task._role.get_name() if getattr(task, "_role", None) is not None else None
        self._emit({"type": "task", "play": self._play, "task": task.get_name(),
                    "action": getattr(task, "action", None), "role": role, "handler": handler})

    def v2_playbook_on_task_start(self, task, is_conditional):
        self._task_start(task, False)

    def v2_playbook_on_handler_task_start(self, task):
        self._task_start(task, True)

    def _result(self, result, status, **extra):
        res = _res(result)
        task = _task(result)
        censored = bool(res.get("censored")) or bool(res.get("_ansible_no_log"))
        role = None
        if task is not None and getattr(task, "_role", None) is not None:
            role = task._role.get_name()
        event = {
            "type": "result",
            "play": self._play,
            "host": _host(result),
            "task": task.get_name() if task is not None else "?",
            "action": getattr(task, "action", None),
            "role": role,
            "status": status,
            "changed": bool(res.get("changed")),
            "no_log": censored,
            "diff": [] if censored else _diffs(res),
            "msg": None if censored else res.get("msg"),
        }
        defer = _defer(res) if not censored else None
        if defer is not None:
            # The one host fact ferry reads (#154): a guard's verdict that the host should be
            # deferred, set just before the guard fails. Only this fact is written, never others.
            event["defer"] = defer
        target = _target(task) if not censored else None
        if target:
            event["target"] = target
        if status == "changed" and not censored:
            try:
                asked = _asked(task, res)
            except Exception:  # noqa: BLE001 - never break a run over a report detail
                asked = []
            if asked:
                event["asked"] = asked
        host = getattr(result, "_host", None)
        name = event["host"]
        if host is not None and name not in self._grouped:
            # The host's inventory groups (ancestors included), once per host: ferry maps hosts to
            # classes with them (#146). Group names only, never variables.
            self._grouped.add(name)
            try:
                event["groups"] = sorted({g.get_name() for g in host.get_groups()})
            except Exception:  # noqa: BLE001 - never break a run over a report detail
                pass
        event.update(extra)
        self._emit(event)

    def v2_runner_on_ok(self, result):
        res = _res(result)
        self._result(result, "changed" if res.get("changed") else "ok")

    def v2_runner_on_failed(self, result, ignore_errors=False):
        self._result(result, "ignored" if ignore_errors else "failed")

    def v2_runner_on_skipped(self, result):
        self._result(result, "skipped")

    def v2_runner_on_unreachable(self, result):
        self._result(result, "unreachable")

    def v2_playbook_on_stats(self, stats):
        hosts = {}
        for host in sorted(stats.processed.keys()):
            hosts[host] = stats.summarize(host)
        self._emit({"type": "stats", "hosts": hosts})
        if self._fh is not None:
            self._fh.close()
            self._fh = None
