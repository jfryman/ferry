"""Why a job was refused or failed, as one value of a fixed set: `cause` in GET /jobs.

/jobs has no login, so it never carries a reason's text (that is on the change and in the service
log). ferry names the value where it writes the text: a reason is a `Why`, a string that knows its
value; an exception has it as `cause`, from its class or from `because()`. Anything without one is
"other". Nothing here reads a text to guess its value.
"""

from __future__ import annotations

from contextlib import contextmanager, suppress

OTHER = "other"
CAUSES = {
    # refused by the change's state or the code host's rules
    "change_closed": "The change is closed or merged",
    "head_moved": "The change, or for an operator run the default branch, has a newer commit",
    "wrong_base": "The change targets a branch that ferry doesn't handle",
    "not_mergeable": "The code host wouldn't merge the change now: a draft, conflicts, open discussions, "
                     "or a required review or check",
    "merge_rules_unreadable": "ferry couldn't read the code host's merge rules, or the change's reviews and checks",
    "not_up_to_date": "The change is behind its base branch, or ferry couldn't tell",
    "rebased": "ferry had the change rebased instead: plan and apply the new head",
    # refused by ferry's own gates
    "approval_missing": "Too few approvals that count",
    "not_allowed": "That person may not do this here",
    "plan_missing": "There is no plan to apply",
    "plan_outdated": "The latest plan no longer fits the change, the config or the time limit",
    "plan_not_clean": "The latest plan had failed, unreachable or blocked hosts",
    "hosts_deferred": "A guard deferred every planned host",
    "policy": "The policy check found something",
    "inventory_locked": "Something else holds the inventory's lock, or ferry couldn't tell",
    "inventory_blocked": "The inventory is blocked after a run that was cut off",
    "switched_off": "Plans or applies are switched off",
    "bad_request": "The command or the request can't be carried out as written",
    "nothing_to_unlock": "The change holds no lock to release",
    "earlier_run": "A run from before a restart may still be going",
    # ferry couldn't do its part
    "collections_failed": "The collections of `requirements.yml` couldn't be installed",
    "credentials_failed": "ferry couldn't get the job's credentials",
    "config_invalid": "The default branch's `ferry.yaml`, or a file that it names, can't be used",
    "checkout_failed": "ferry couldn't check out the code",
    "code_host_failed": "The code host didn't answer, or answered with an error",
    "not_started": "Ansible could not be started",
    "state_not_saved": "ferry couldn't save its state",
    "restarted": "ferry stopped or restarted before the job was through",
    "lease_expired": "The operator run's lease ran out",
    # Ansible ran
    "playbook_failed": "Ansible ran, and not cleanly",
    "timed_out": "Ansible was stopped at the job's time limit",
    OTHER: "Something else: see the change or the service log",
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


def of_outcome(out) -> str | None:
    """The value of an engine Outcome: why it was refused, or how Ansible ended; None if it's fine."""
    if out.ok:
        return None
    if out.reasons:
        return cause_of(out.reasons[0])
    if out.run is None:
        return OTHER
    return "timed_out" if out.run.timed_out else "playbook_failed"


def of_job(result: dict) -> str | None:
    """The value of a finished job's result (service._run_job): of the first thing that stopped it, as the
    change names it first. None for a job that is ok or was skipped."""
    if result["result"] in ("ok", "skipped"):
        return None
    if result.get("cause"):
        return known(result["cause"])
    outcomes = list((result.get("inventories") or {}).values())
    if any(o.get("unsaved") for o in outcomes):
        return "state_not_saved"
    for o in [*(o for o in outcomes if not o["ok"]), result]:
        why = known(o.get("cause")) or cause_of((o.get("reasons") or [None])[0])
        if why != OTHER:  # an inventory that wasn't run because of another one only says so
            return why
    return "playbook_failed" if result.get("apply_failed") else OTHER
