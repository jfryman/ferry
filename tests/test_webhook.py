import pytest

from ferry.webhook import classify_command, command_options, parse_note_event, trigger_pipeline


@pytest.mark.parametrize("action", ["plan", "apply"])
@pytest.mark.parametrize("option", ["-p base", "-p   base", "--playbook base", "--playbook=base"])
def test_shared_project_selector(action, option):
    kind, match = classify_command(f"/ferry {action} lab {option}")
    assert kind == "run"
    assert command_options(match) == {"playbook": "base"}


@pytest.mark.parametrize("options", ["-p base --playbook apps", "--playbook base -p apps", "-p base -p apps"])
def test_project_alias_duplicates_refused(options):
    assert classify_command(f"/ferry plan {options}") == ("bad", None)


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_ci_listener_round_trips_named_project(action):
    payload = {"object_kind": "note", "user": {"username": "operator"},
               "object_attributes": {"noteable_type": "MergeRequest", "note": f"/ferry {action} -p base"},
               "merge_request": {"iid": 2, "state": "opened", "source_branch": "feature",
                                 "source_project_id": 1, "target_project_id": 1}}
    command = parse_note_event(payload, "ferry")
    assert command is not None and command.playbook == "base" and command.action == action

    class Client:
        def request(self, method, path, data):
            assert data["variables"]["FERRY_PLAYBOOK"] == "base"
            return {"id": 12}

    assert trigger_pipeline(Client(), "example", "token", command) == 12
    for option in ("--limit all", "--tags base", "--skip-tags base"):
        payload["object_attributes"]["note"] = f"/ferry apply -p base {option}"
        assert parse_note_event(payload, "ferry") is None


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
