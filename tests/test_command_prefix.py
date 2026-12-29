"""Command-prefix parity and help-only corrections."""
from string import ascii_lowercase

import pytest

from ferry.webhook import classify_command, parse_note_event
from test_gitlab import note_event
from test_inventory_blocks import world  # noqa: F401


VERBS = ("plan", "apply", "unlock", "release", "help")
PREFIXES = ("ferry", "Ferry", "FERRY", "/ferry", "/Ferry", "/FERRY")
PUNCTUATION = ".,!?;:"
# For each representative tail, the verbs whose grammar permits it.
TAILS = {
    "": {"plan", "apply", "unlock", "help"},
    " homelab": {"plan", "apply", "unlock"},
    " -i homelab": {"plan", "apply", "unlock", "release"},
    " --inventory=homelab": {"plan", "apply", "unlock"},
    " -p base": {"plan", "apply", "release"},
    " homelab --limit web": {"plan", "apply", "release"},
    " --tags base": {"plan", "apply", "release"},
    " --sha deadbee": {"plan", "apply", "release"},
    " --sha invalid": {"release"},
    " are nice": {"release"},
    " are out today": {"release"},
}


def edits(word):
    return (
        {word[:i] + c + word[i:] for i in range(len(word) + 1) for c in ascii_lowercase}
        | {word[:i] + word[i + 1:] for i in range(len(word))}
        | {word[:i] + c + word[i + 1:] for i in range(len(word)) for c in ascii_lowercase}
        | {word[:i] + word[i:i + 2][::-1] + word[i + 2:] for i in range(len(word) - 1)}
    ) - {word}


NEIGHBORS = {verb: edits(verb) for verb in VERBS}


def check(text, expected):
    parsed = classify_command(text)
    assert (parsed[0] if parsed else None) == expected, text
    ci = parse_note_event(note_event(text), "ferry-bot")
    assert (ci is not None) == (expected == "run" and not (
        "apply" in text.split() and any(opt in text.split() for opt in ("--limit", "--tags"))
    )), text


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("tail,allowed", TAILS.items())
def test_generated_typo_and_punctuation_table(prefix, tail, allowed):
    slash = prefix.startswith("/")
    for verb in VERBS:
        kind = "run" if verb in {"plan", "apply"} else verb
        check(f"{prefix} {verb}{tail}", kind if verb in allowed else "bad")
        for punct in PUNCTUATION:
            check(f"{prefix} {verb}{punct}{tail}", "bad")
    for typo in sorted(set.union(*NEIGHBORS.values()) - set(VERBS)):
        near_allowed = any(typo in NEIGHBORS[v] for v in allowed)
        expected = "bad" if slash or not tail or near_allowed else None
        check(f"{prefix} {typo}{tail}", expected)
        for punct in PUNCTUATION:
            check(f"{prefix} {typo}{punct}{tail}", expected)


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("space", (" ", "\t", "\u00a0"))
def test_command_line_whitespace(prefix, space):
    command = f"{prefix}{space}plan homelab"
    check(f" \t\r\n\n  {command}", "run")
    for before in ("prose\n", "> ", "\n    ", "\n\t", "```\n"):
        check(before + command, None)


@pytest.mark.parametrize("prefix", ("ferry", "/ferry"))
@pytest.mark.parametrize("tail,expected", [
    (" aply homelab", "bad"),
    (" pln homelab -p base", "bad"),
    (" plan.", "bad"),
    (" apply, please", "bad"),
    (" plans are nice", None),
    (" is down again", None),
    (" apply failed", "unknown"),
    ("\u00a0plan homelab", "run"),
    ("\tplan homelab", "run"),
])
def test_webhook_help_or_plan_on_both_hosts(world, prefix, tail, expected):
    if expected is None and prefix.startswith("/"):
        expected = "bad"
    text = prefix + tail
    if expected == "run":
        text = "\n \n" + text
    _, response = world.command(text)
    jobs = world.drain()
    notes = world.comments if hasattr(world, "comments") else world.notes
    if expected == "run":
        assert len(jobs) == len(world.runner.requests) == 1
        assert jobs[0]["ok"]
    else:
        assert world.runner.requests == []
        if expected == "bad":
            assert jobs == [] and response == "not understood: help posted"
            assert len(notes) == 1 and "/ferry plan" in notes[0]["body"]
        elif expected == "unknown":
            assert "unknown inventory" in notes[-1]["body"].lower()
        else:
            assert jobs == [] and notes == []
