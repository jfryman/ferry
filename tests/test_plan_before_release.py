"""Plans go on while an inventory is blocked, but only a plan from after the release may be applied."""
import pytest

from test_restart import Restartable, kind  # noqa: F401
from test_service import NOW, clean_run


@pytest.mark.parametrize("change", [1, 2], ids=["same change", "another change"])
@pytest.mark.parametrize("who", ["person", "ferry"])
def test_only_a_plan_from_after_the_release_counts(kind, repo, tmp_path, change, who):  # noqa: F811
    side = Restartable(kind, repo, tmp_path, runs=[clean_run() for _ in range(4)])
    now = [NOW]
    side.svc.clock = lambda: now[0]
    side.svc.state.block_put(dict(
        run_id="cut-off", job=0, pr=change, inventory="homelab", sha=side.w.sha, hosts=["ntp-1"], started=NOW - 120,
        deadline=NOW - 60, reason="ferry ended while it ran", at=NOW - 60, code="b10c0001"))
    side.planned()  # while blocked
    now[0] += 30
    [block] = side.svc.state.blocks()
    side.svc.inventory_blocks.release(block, who, "looked at the hosts")
    requests = list(side.runner.requests)
    side.say("/ferry apply")
    assert not side.one()["ok"]
    assert side.runner.requests == requests
    assert "before the inventory's block was released" in "\n".join(side.bodies()[-2:])
    now[0] += 30
    side.planned()
    side.say("/ferry apply")
    assert side.one()["ok"]
    assert [r.check for r in side.runner.requests[len(requests):]] == [True, False]
