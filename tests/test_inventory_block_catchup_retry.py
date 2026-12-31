"""Blocked catch-ups keep their pending work without flooding job history."""
from test_inventory_blocks import world, cutoff
from test_service import NOW


def test_blocked_catchup_moves_next_check_before_next_tick(world):
    cutoff(world)
    world.svc.settings.catchup_interval_minutes = 15
    world.svc.state.defer_put(dict(inventory="homelab", host="example-host", pr=1, sha=world.sha,
        run_id=None, reasons=[], until=None, since=NOW, state="pending", next_check=NOW - 1, checks=0))
    queued = 0
    for _ in range(5):
        queued += len(world.svc.catchup_tick())
        world.drain()
    assert queued == 1
    [pending] = world.svc.state.defer_rows("homelab")
    assert pending["next_check"] == NOW + 15 * 60
    [job] = world.svc.state.jobs(50)
    assert (job["result"], job["cause"]) == ("refused", "inventory_blocked")  # nothing ran (#250)
    assert world.runner.requests == []
    assert len(world.svc.state.blocks()) == 1
