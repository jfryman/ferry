"""Exercise shared intake through actual deliveries on both code hosts."""
import pytest

from ferry import render
from ferry.sanitize import Redactor
from ferry.scope import Scope
from test_inventory_blocks import world  # noqa: F401  (both service fixtures)
from ferry.results import RunResult
from test_service import NOW
from test_webhook import SILENT


def notes(world):
    return world.comments if hasattr(world, "comments") else world.notes


def test_prose_quotes_and_code_get_no_reply(world):
    for text in SILENT:
        assert world.command(text) == (202, "not a ferry command")
    assert not notes(world) and world.svc.jobs.empty()


@pytest.mark.parametrize("text", ["ferry aply", "ferry apply broke the web hosts again"])
def test_malformed_commands_get_help_without_work(world, text):
    assert world.command(text) == (202, "not understood: help posted")
    assert render.HELP in notes(world)[-1]["body"]
    assert world.svc.jobs.empty()


def test_capitalized_prefix_queues_plan(world):
    assert world.command("Ferry plan homelab") == (202, "plan queued")
    assert world.svc.jobs.get().inventory == "homelab"


def test_explicit_unknown_inventory_runs_nothing(world, monkeypatch):
    monkeypatch.setattr(world.svc.workspace, "pull_request", lambda *a: pytest.fail("checked out change"))
    assert world.command("ferry apply failed") == (202, "apply queued")
    [result] = world.drain()
    assert "unknown inventory" in result["error"] and "failed" in result["error"]
    assert any("unknown inventory" in note["body"] for note in notes(world))
    assert not world.runner.requests


def test_renderer_output_has_no_command_even_from_another_account(world, monkeypatch):
    monkeypatch.setattr(world.svc.vcs, "bot_username", lambda: None)
    red, sha = Redactor(), world.sha
    bodies = [
        render.help_comment(), render.help_comment("ferry aply"),
        render.plan_comment("prod", sha, Scope(), None, {}, red, 10000),
        render.apply_comment("prod", sha, RunResult(0), {}, red, 10000),
        render.refusal_comment("apply", "prod", sha, ["ferry apply"], red),
        render.ack_comment("apply", "prod", sha, "queued", 1),
        render.unlock_comment("prod", "example-user", NOW),
        render.unsaved_text("prod", ["host.example.com"], red),
    ]
    for body in bodies:
        assert world.command(body) == (202, "not a ferry command"), body
    assert not notes(world) and world.svc.jobs.empty()
