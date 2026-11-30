"""Shared CLI/API validation of client-asserted Ansible tag selection."""
import re


def validate_tags(value):
    """None means all tasks; preserve an explicit list exactly (including order/duplicates)."""
    if value is not None and (not isinstance(value, str) or len(value) > 1024 or
            not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*(,[A-Za-z0-9_][A-Za-z0-9_.-]*)*', value)):
        raise ValueError('tags must be a comma-separated list of tag names (letters, digits, _, ., -; start with a letter, digit or _)')
    return value
