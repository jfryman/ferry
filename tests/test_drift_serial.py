"""An all-failed serial batch also prevents later plays from running."""
import json
import shutil

import pytest

from ferry.engine import Engine
from ferry.runner import AnsibleRunner
from ferry.sanitize import Redactor
from test_engine import Clock, SHA, env  # noqa: F401


@pytest.mark.parametrize("unreachable", [False, True])
def test_drift_reports_serial_abort(env, repo, tmp_path, unreachable):
    binary = shutil.which("ansible-playbook")
    if not binary:
        pytest.skip("requires ansible-core")
    cfg, vcs, locks, _, _ = env
    inv = repo / cfg.inventories[0].path / "hosts.yml"
    inv.write_text(
        "[voters]\nfirst ansible_connection=local\nsecond ansible_connection=local\n"
        "[later]\nlater ansible_connection=local\n"
        + ("[voters:vars]\nansible_host=127.0.0.1\nansible_port=1\n" if unreachable else "")
    )
    if unreachable:
        inv.write_text(inv.read_text().replace("first ansible_connection=local", "first ansible_connection=ssh"))
    (repo / cfg.playbook).write_text(
        "- hosts: voters\n  serial: 1\n  gather_facts: false\n  tasks:\n"
        + ("    - ansible.builtin.ping:\n" if unreachable else "    - ansible.builtin.fail:\n")
        + "- hosts: later\n  gather_facts: false\n  tasks:\n    - ansible.builtin.debug: {msg: later}\n"
    )
    runner = AnsibleRunner(repo, cfg.guard.busy_marker, binary, timeout=20)
    out = Engine(cfg, repo, runner, vcs, locks, Redactor([], [], []), Clock()).drift(
        SHA, write_report=False, out_dir=tmp_path
    )
    assert not out.ok
    summary = json.loads((tmp_path / "drift.json").read_text())["hosts"]
    assert summary["first"]["state"] == ("unreachable" if unreachable else "failed")
    for name in ("second", "later"):
        assert summary[name]["state"] == "not_reached"
        prom = (tmp_path / "drift.prom").read_text()
        assert f'host="{name}",state="not_reached"' in prom
        assert f'host="{name}"}} 0' not in prom
