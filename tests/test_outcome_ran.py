"""Run classification follows runner activity, not the presence of a reason."""

import pytest

from ferry.service import Job
from test_cut_off import CutRunner, HANGS
from test_plan_playbook import affected_both, record
from test_service import clean_run, failed_run, states
from test_shared_plans import Side, kind  # noqa: F401


@pytest.mark.parametrize("named", [False, True], ids=["ordinary", "project"])
@pytest.mark.parametrize("case", ["cut", "unclean", "gate", "clean"])
def test_run_outcome(kind, repo, tmp_path, monkeypatch, named, case):
    if named:
        path = repo / "ferry.yaml"
        path.write_text("playbooks: [{name: site, path: site.yml}]\n" + path.read_text())
    side = Side(kind, repo, tmp_path, runs=[failed_run() if case == "unclean" else clean_run()])
    affected_both(side)
    posted = record(side)
    runner = side.runner
    if case == "cut":
        runner = CutRunner()
        monkeypatch.setattr(side.runner, "run", runner.run)
    side.say(("/ferry apply" if case == "gate" else "/ferry plan") + (" -p site" if named else ""))
    result = side.one()
    ran = bool(runner.requests)
    assert ran == (case != "gate")
    assert result["inventories"]["homelab"]["ran"] is ran
    assert result["result"] == ("ok" if case == "clean" else "failed" if ran else "refused")
    if case == "cut":
        [body] = [note["body"] for note in side.said if "⏱️ **Job timed out" in note["body"]]
        assert f"after 900s.** ferry killed it at the time limit, so it is not complete. It was in task `{HANGS}`. " \
               "1 host(s) had not finished it: `ntp-1`." in body
        context = "ferry/plan: homelab" + ("/site" if named else "")
        assert states(posted, context)[-1][0] == "failure"


def test_scheduled_drift_outcome(kind, repo, tmp_path, monkeypatch):
    side = Side(kind, repo, tmp_path)
    runner = CutRunner()
    monkeypatch.setattr(side.runner, "run", runner.run)
    side.svc.jobs.put(Job("drift"))
    result = side.one()
    assert runner.requests
    assert result["drift"]["homelab"]["ran"] is bool(runner.requests)
    assert result["result"] == "failed"


def test_cli_drift_outcome(repo, monkeypatch, capsys):
    from ferry import cli
    from test_cut_off import engine, WHY

    runner = CutRunner()
    eng, _ = engine(repo, runner)
    monkeypatch.setattr(cli, "build_engine", lambda *a, **kw: eng)
    status = cli.main(["drift", "--no-report"])
    assert runner.requests and status == 1
    assert WHY in capsys.readouterr().err
