"""Typed operator authorization selectors, with one-release legacy compatibility."""
import logging
from functools import lru_cache

log = logging.getLogger(__name__)


@lru_cache(maxsize=3)
def _warn_legacy(source):
    log.warning("Bare run selectors in %s are deprecated; use sub: or group: prefixes", source)


def _selector(value, source, expected=None):
    kind, sep, name = value.partition(":")
    if sep and kind in ("sub", "group"):
        if not name.strip():
            raise ValueError(f"{source}: empty run selector")
        if expected is not None and kind != expected:
            raise ValueError(f"{source}: run selectors must use {expected}:")
        return kind, name
    _warn_legacy(source)
    return expected, value


def validate(values, source):
    if not isinstance(values, list) or not all(isinstance(x, str) and x for x in values):
        raise ValueError(f"{source}: run_allowed must be a list of subjects/groups")
    for value in values:
        _selector(value, "apply.run_allowed")


def env_entries(raw, source, kind):
    """Normalize an env list into values of the variable's existing claim type."""
    return tuple(_selector(value, source, kind)[1]
                 for item in raw.split(",") if (value := item.strip()))


def matches(values, claims):
    subject = claims["sub"]
    groups = {g for g in claims.get("groups", []) if g}
    for value in values:
        kind, name = _selector(value, "apply.run_allowed")
        if ((kind != "group" and name == subject) or
                (kind != "sub" and name in groups)):
            return True
    return False
