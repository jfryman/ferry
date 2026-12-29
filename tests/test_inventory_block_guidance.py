"""A cut-off apply's comment and job page tell the same recovery instructions."""
from test_job_page import watched, kind, dies_in_run


def test_returned_cutoff_names_block_in_comment_and_page(watched, monkeypatch):
    w = watched()
    w.planned("/ferry plan homelab")
    run = w.runner.run
    def killed(request):
        result = run(request)
        if not request.check:
            result.timed_out = True
        return result
    monkeypatch.setattr(w.runner, "run", killed)
    w.say("/ferry apply homelab")
    page = w.link()
    assert not w.one()["ok"]
    assert len(w.svc.state.blocks()) == 1
    code = w.svc.state.blocks()[0]["code"]
    command = f"ferry release homelab {code} REASON"
    assert command in w.bodies()[-1]
    assert "Tasks may still be running on hosts" in w.bodies()[-1]
    assert command in w.text(page)
    assert w.svc.live.job(page).state["invs"][0]["state"] == "blocked"


def test_restart_cutoff_does_not_suggest_immediate_apply(watched):
    w = watched()
    w.planned("/ferry plan homelab")
    w.say("/ferry apply homelab")
    page = w.link()
    dies_in_run(w)
    w.restart()
    assert len(w.svc.state.blocks()) == 1
    code = w.svc.state.blocks()[0]["code"]
    command = f"ferry release homelab {code} REASON"
    assert command in w.bodies()[-1]
    assert "Tasks may still be running on hosts" in w.bodies()[-1]
    assert command in w.text(page)
    assert "run `/ferry apply` again" not in w.bodies()[-1]
