# ferry_events: write one JSON line per task result to $FERRY_EVENTS_FILE.
#
# An aggregate callback, so the normal stdout callback still prints the human log in CI.
# Ansible hands callbacks a clean copy of each result: for no_log tasks that copy is already
# censored (no diff, no output). We additionally drop diff/msg whenever the result says it was
# censored, so a no_log task can only ever show up as "changed".
#
# Every line carries `t` (epoch seconds), and play and task starts are their own lines: the service
# turns them into trace spans (ferry/tracing.py). Task arguments are never written.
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
import time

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
            event["hosts"] = [h.get_name() for h in inventory.get_hosts(play.hosts)][:5000]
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
