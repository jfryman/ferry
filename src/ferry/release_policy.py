"""Manual release authorization: code-host logins and OIDC claims are separate."""
import re

from . import render, run_selectors


def validate(values):
    where = "ferry.yaml: apply.release_allowed"
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError(f"{where} must be a list of code-host logins, sub: or group: selectors")
    for value in values:
        if value.startswith(("sub:", "group:")):
            run_selectors.validate([value], where)
        elif not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
            raise ValueError(f"{where}: expected a code-host login, sub: or group: selector")


def refusal(values, *, login=None, claims=None):
    """None means the existing release checks suffice, or this extra gate passed."""
    if values is None:
        return None
    if login is not None:
        candidates = [value for value in values if ":" not in value]
        matched = any(login.lower() == value.lower() for value in candidates)
    else:
        candidates = [value for value in values if ":" in value]
        matched = run_selectors.matches(candidates, claims)
    if matched:
        return None
    who = ", ".join(render.inline(value) if login is not None else ascii(value) for value in candidates) or "nobody"
    return f"apply.release_allowed permits release via this channel by: {who}"
