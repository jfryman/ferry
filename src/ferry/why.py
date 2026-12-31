"""Why a job was refused or failed, as one value of a fixed set: `cause` in GET /jobs.

/jobs has no login, so it never carries a reason's text (that is on the change and in the service
log). ferry names the value where it writes the text: a reason is a `Why`, a string that knows its
value; an exception has it as `cause`, from its class or from `because()`. Anything without one is
"other". Nothing here reads a text to guess its value.
"""

from __future__ import annotations

from contextlib import contextmanager, suppress

OTHER = "other"
# Who has to do something. "ferry" and "run" must never be mixed up: where ferry can't tell, it's "other".
KINDS = {
    "change": "Act on the change or the command",
    "wait": "Wait, then try again",
    "hosts": "Look at the hosts first",
    "ferry": "Look at ferry, or at what it needs",
    "run": "Look at the run's result",
    "unknown": "See the change or the service log",
}
CAUSES = {  # value -> (kind, meaning)
    "approval_missing": ("change", "Too few approvals that count, ferry's own rule or the code host's"),
    "plan_missing": ("change", "There is no plan to apply"),
    "plan_outdated": ("change", "The latest plan no longer fits the change or the config, or is too old"),
    "plan_not_clean": ("change", "The latest plan had failed, unreachable or blocked hosts"),
    "not_up_to_date": ("change", "The change is behind its base branch"),
    "rebased": ("change", "ferry had the change rebased instead: plan and apply the new head"),
    "not_mergeable": ("change", "The code host wouldn't merge the change now: a draft, conflicts, open discussions, "
                                "requested changes or a required check"),
    "head_moved": ("change", "The change, or for an operator run the default branch, has a newer commit"),
    "change_closed": ("change", "The change is closed or merged"),
    "wrong_base": ("change", "The change targets a branch that ferry doesn't handle"),
    "policy": ("change", "The policy check found something"),
    "not_allowed": ("change", "That person may not do this here"),
    "bad_request": ("change", "The command or the request can't be carried out as written"),
    "nothing_to_unlock": ("change", "The change holds no lock to release"),
    "inventory_locked": ("wait", "Another change or run holds the inventory's lock"),
    "hosts_deferred": ("wait", "A guard deferred every planned host, or any host in a scope: all project"),
    "earlier_run": ("wait", "A run from before a restart may still be going"),
    "inventory_blocked": ("hosts", "The inventory is blocked after a run that was cut off"),
    "cut_off": ("hosts", "This run was cut off: no proof that Ansible ended by itself. After an apply the inventory is "
                         "blocked"),
    "timed_out": ("hosts", "Ansible was stopped at the job's time limit. After an apply the inventory is blocked"),
    "lease_expired": ("hosts", "The operator run's lease ran out. After an apply the inventory is blocked"),
    "merge_rules_unreadable": ("ferry", "ferry couldn't read the code host's merge rules, or the change's reviews and "
                                        "checks, for example without the permission"),
    "collections_failed": ("ferry", "The collections of `requirements.yml` couldn't be installed"),
    "credentials_failed": ("ferry", "ferry couldn't get the job's credentials"),
    "config_invalid": ("ferry", "The default branch's `ferry.yaml`, or a file that it names, can't be used"),
    "checkout_failed": ("ferry", "ferry couldn't check out the code"),
    "code_host_failed": ("ferry", "The code host didn't answer, or answered with an error"),
    "not_started": ("ferry", "Ansible could not be started"),
    "state_not_saved": ("ferry", "ferry couldn't save its state"),
    "switched_off": ("ferry", "Plans or applies are switched off"),
    "restarted": ("ferry", "ferry stopped or restarted before the job was through. If an apply was running, "
                           "`inventory_blocks` lists its inventory"),
    "playbook_failed": ("run", "A task failed, or a host was unreachable or blocked by a guard"),
    OTHER: ("unknown", "Something else, or ferry can't tell"),
}


class Why(str):
    """A reason for people that also knows its value for /jobs. Any edit of the text makes a plain string."""

    cause = OTHER

    def __new__(cls, cause: str, text: str) -> Why:
        if cause not in CAUSES:
            raise ValueError(f"unknown cause {cause!r}")
        why = super().__new__(cls, text)
        why.cause = cause
        return why


def known(value) -> str | None:
    """`value` if it's one of ours, None for None, else "other": what /jobs may show."""
    if value is None:
        return None
    return value if isinstance(value, str) and value in CAUSES else OTHER


def cause_of(what) -> str:
    """The value of a reason, or of an exception: its own, or that of the reason it was raised with."""
    if isinstance(what, BaseException):
        what = next((a for a in what.args if isinstance(a, Why)), what)
    return known(getattr(what, "cause", None)) or OTHER


@contextmanager
def because(cause: str):
    """An exception from in here has this value, unless it already has one."""
    if cause not in CAUSES:
        raise ValueError(f"unknown cause {cause!r}")
    try:
        yield
    except Exception as e:
        if cause_of(e) == OTHER:
            with suppress(AttributeError):
                e.cause = cause
        raise


def ran(*, timed_out, ended, failed) -> str:
    """How a run of Ansible went wrong. Without a host that failed, Ansible itself gave up: that can be the
    change's playbook as well as something missing on ferry's side, so it's "other"."""
    if timed_out:
        return "timed_out"
    if not ended:
        return "cut_off"
    return "playbook_failed" if failed else OTHER


def of_run(run) -> str:
    return ran(timed_out=run.timed_out, ended=run.ended_by_itself,
               failed=any(h.state in ("failed", "unreachable", "blocked") for h in run.hosts.values()))


def of_record(meta: dict) -> str:
    """The same from a run's posted result, which only counts the failed tasks."""
    return ran(timed_out=meta.get("killed_at_limit"), ended=meta.get("ended") is not False,
               failed=(meta.get("counts") or {}).get("failed_tasks"))


def of_reasons(reasons) -> str:
    """The first one that ferry can name, in the order in which the change names them."""
    return next((c for c in map(cause_of, reasons) if c != OTHER), OTHER)


def of_outcome(out) -> str | None:
    """The value of an engine Outcome: why it was refused, or how Ansible ended; None if it's fine."""
    if out.ok:
        return None
    if out.reasons:
        return of_reasons(out.reasons)
    return OTHER if out.run is None else of_run(out.run)


def of_job(result: dict) -> str | None:
    """The value of a finished job's result (service._run_job): of the first thing that stopped it. None for a
    job that is ok or was skipped."""
    if result["result"] in ("ok", "skipped"):
        return None
    if result.get("cause"):
        return known(result["cause"])
    outcomes = list((result.get("inventories") or {}).values())
    if any(o.get("unsaved") for o in outcomes):
        return "state_not_saved"
    for o in [*(o for o in outcomes if not o["ok"]), result]:
        why = known(o.get("cause")) or of_reasons(o.get("reasons") or [])
        if why != OTHER:  # an inventory that wasn't run because of another one only says so
            return why
    return OTHER
