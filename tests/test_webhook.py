import pytest


def test_classify_command():
    from ferry.webhook import classify_command
    assert classify_command("/ferry plan homelab")[0] == "run"
    kind, m = classify_command("/ferry unlock --inventory=homelab\nbecause it's stuck")
    assert kind == "unlock" and m.group(1) == "homelab"
    assert classify_command("/ferry unlock")[1].group(1) is None
    assert classify_command("  /ferry help ") == ("help", None)
    for bad in ("/ferry", "/ferry aply", "/ferry plan prod extra", "/ferry unlock a b"):
        assert classify_command(bad) == ("bad", None), bad
    for other in ("", "lgtm", "/ferryman", "/plan", "see /ferry help", "> /ferry plan"):
        assert classify_command(other) is None, other




CASES = [
    ("plan", "run"), ("apply", "run"), ("plan -i dev", "run"),
    ("apply --inventory=prod --sha deadbee", "run"),
    ("plan --inventory dev --skip-tags=slow --tags 'a,b' --limit 'web:!db' --sha deadbee", "run"),
    ("unlock", "unlock"), ("unlock -i dev", "unlock"), ("unlock --inventory=dev", "unlock"),
    ("release dev deadbeef checked hosts", "release"),
    ("help", "help"), ("-h", "help"), ("--help", "help"),
    ("plan --sha bad", "bad"), ("apply --sha deadbee --sha deadbee", "bad"),
    ("apply broke the web hosts again", "bad"), ("aply", "bad"),
]
SILENT = [
    "plan", "apply", "see ferry plan", "> ferry apply", "```\nferry apply\n```",
    "~~~\nferry apply\n~~~", "    ferry apply", "\tferry apply", "\nferry apply",
    "ferry-dev apply", "ferry: apply", "ferryapply", "ferry is down again",
]


@pytest.mark.parametrize("command,kind", CASES)
def test_command_prefix_parity(command, kind):
    from ferry.webhook import classify_command, parse_note_event
    from test_gitlab import note_event

    def parsed(prefix):
        actual, match = classify_command(f"{prefix} {command}\nsecond line")
        assert actual == kind
        return match.groups() if match else None

    assert parsed("ferry") == parsed("Ferry") == parsed("/ferry")
    legacy = parse_note_event(note_event(f"/ferry {command}"), "ferry-bot")
    assert bool(legacy) == (kind == "run")
    assert parse_note_event(note_event(f"ferry {command}"), "ferry-bot") == legacy


@pytest.mark.parametrize("text", SILENT)
def test_not_a_command(text):
    from ferry.webhook import classify_command, parse_note_event
    from test_gitlab import note_event

    assert classify_command(text) is None
    assert parse_note_event(note_event(text), "ferry-bot") is None
