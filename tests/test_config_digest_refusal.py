from fakes import FakeRunner, FakeVCS, ev_result, ev_stats, stats
from ferry import config, render
from ferry.engine import Engine
from ferry.locks import MemoryLocks
from ferry.sanitize import Redactor

SHA = "c0ffee" + "0" * 34
NOW = 1_800_000_000.0


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def _clean_plan_run():
    diff = [{
        "before": "server old\n",
        "after": "server 10.0.0.4 iburst prefer trust\n",
        "before_header": "/etc/chrony/chrony.conf",
        "after_header": "/etc/chrony/chrony.conf",
    }]
    return ([ev_result("dns-1", "Write chrony.conf", "changed", role="chrony", diff=diff),
             ev_stats(**{"dns-1": stats(ok=5, changed=1)})], 0)


def test_apply_refusal_on_config_digest_mismatch_mentions_effective_config_and_upgrade_defaults(repo):
    cfg = config.load(repo / "ferry.yaml")
    vcs = FakeVCS()
    locks = MemoryLocks()
    clock = Clock()
    red = Redactor(cfg.redact.patterns, cfg.redact.env_vars, cfg.redact.sensitive_paths, environ={})

    vcs.add_cr(1, SHA, files=["inventories/homelab/host_vars/dns-1.yml"])
    eng = Engine(cfg, repo, FakeRunner(_clean_plan_run()), vcs, locks, red, clock)
    assert eng.plan(1, SHA, "pip").ok

    # Simulate a config digest mismatch (e.g., after a ferry version upgrade changed defaults)
    # without modifying ferry.yaml.
    old_digest = cfg.digest()
    cfg.max_comment_chars += 1  # forces a different effective digest
    assert cfg.digest() != old_digest

    out = eng.apply(1, SHA, "james")
    assert not out.ok
    body = vcs.notes[1][-1].body
    assert "effective config" in body.lower()
    assert "upgrade" in body.lower()
    assert "re-run the plan" in body.lower()
