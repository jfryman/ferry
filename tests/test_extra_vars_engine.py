import json
from dataclasses import replace
from pathlib import Path

import pytest

from fakes import FakeRunner
from ferry import config, render
from ferry.engine import Engine, nothing_to_apply, unchanged
from test_engine import SHA, SHA2, clean_plan_run, env


class ReadingRunner(FakeRunner):
    def __init__(self, *runs):
        super().__init__(*runs)
        self.values = []

    def run(self, request):
        self.values.append(json.loads(Path(request.extra_vars_file).read_text()) if request.extra_vars_file else None)
        return super().run(request)


def setup(env, named=True):
    cfg, vcs, locks, clock, make = env
    cfg.playbooks = [config.PlaybookConfig('site', cfg.playbook, extra_vars=['app_apply_now'])]
    vcs.add_cr(1, SHA, files=['inventories/homelab/host_vars/dns-1.yml'])
    vcs.approvals[1] = ['james']
    base, _ = make()
    runner = ReadingRunner(*([clean_plan_run()] * 8))
    engine = Engine(cfg, base.repo, runner, vcs, locks, base.red, clock, marker_key=b'test-key')
    return cfg, vcs, runner, engine


def test_extra_vars_bound_to_plan_and_replayed_from_private_file(env):
    cfg, vcs, runner, engine = setup(env)
    values = {'app_apply_now': False}
    plan = engine.plan(1, SHA, 'pip', extra_vars=values)
    assert plan.ok and plan.extra['extra_vars'] == values
    assert plan.extra['config'] == cfg.digest() + ':extra-vars-v1'
    assert runner.values == [values]
    assert not Path(runner.requests[0].extra_vars_file).exists()
    assert 'app&#95;apply&#95;now &#40;boolean&#41;&#58; false' in plan.note_body
    assert 'boolean' in plan.note_body and 'false' in plan.note_body
    assert plan.note_body.index('Extra variables') < plan.note_body.index('Apply:')
    assert engine.apply(1, SHA, 'pip').ok
    assert runner.values == [values, values]
    assert not engine.project_gate(1, SHA, 'homelab')[0]
    assert any('plain plan and apply' in item for item in engine.project_gate(1, SHA, 'homelab')[1])
    assert engine.plan(1, SHA, 'pip').ok
    assert not engine.project_gate(1, SHA, 'homelab')[0]
    assert engine.apply(1, SHA, 'pip').ok
    assert engine.project_gate(1, SHA, 'homelab')[0]
    assert runner.values[-2:] == [None, None]


@pytest.mark.parametrize('value', [
    {'unlisted': 'x'}, {'app_apply_now': '{{ 6*7 }}'}, {'ansible_connection': 'local'},
    {'app_apply_now': [{'nested': '{% ordinary'}]}, {'app_apply_now': {'{# ordinary': 'text'}},
    {'app_apply_now': '#jinja2: ordinary'}, {'app_apply_now': 'before #JiNjA2: ordinary\nafter'},
    {'app_apply_now': [{'nested': '#JINJA2: ordinary'}]},
    {'app_apply_now': [{'before #jinja2: ordinary': 'text'}]},
    *({'app_apply_now': [{'nested': {key: 'ordinary'}}]} for key in
      ['__ansible_unsafe', '__ansible_vault', '__ansible_future', '__AnSiBlE_future']),
    {'__private': 'ordinary'},
])
def test_extra_vars_plan_refusal_precedes_runner_and_lock(env, value):
    cfg, vcs, runner, engine = setup(env)
    out = engine.plan(1, SHA, 'pip', extra_vars=value)
    assert not out.ok and runner.requests == []
    assert engine.locks.get('homelab') is None


def test_extra_vars_apply_rechecks_allowed_names_and_pinned_plan(env):
    cfg, vcs, runner, engine = setup(env)
    plan = engine.plan(1, SHA, 'pip', extra_vars={'app_apply_now': True}).extra
    cfg.playbooks[0].extra_vars = []
    out = engine.apply(1, SHA, 'pip')
    assert not out.ok and len(runner.requests) == 1
    assert any('effective config changed' in reason for reason in out.reasons)
    assert any('not allowed' in reason for reason in out.reasons)
    cfg.playbooks[0].extra_vars = ['app_apply_now']
    changed = dict(plan, extra_vars={'app_apply_now': False})
    vcs.post_note(1, render.marker('plan', changed, engine.marker_key))
    assert engine._plan_digest(changed) != engine._plan_digest(plan)
    assert not engine.apply(1, SHA, 'pip', expected_plan=plan).ok
    assert len(runner.requests) == 1


def test_extra_vars_owed_survives_push_and_partial_plain_replan(env):
    cfg, vcs, runner, engine = setup(env)
    assert engine.plan(1, SHA, 'pip', extra_vars={'app_apply_now': 'false'}).ok
    assert engine.apply(1, SHA, 'pip').ok
    vcs.crs[1] = replace(vcs.crs[1], head_sha=SHA2)
    assert engine.plan(1, SHA2, 'pip', tags='only_this').ok
    assert engine.apply(1, SHA2, 'pip').ok
    assert not engine.project_gate(1, SHA2, 'homelab')[0]
    assert engine.plan(1, SHA2, 'pip').ok
    assert engine.apply(1, SHA2, 'pip').ok
    assert engine.project_gate(1, SHA2, 'homelab')[0]


@pytest.mark.parametrize('noop', [False, True])
def test_extra_vars_never_auto_pass_even_with_no_hosts(noop):
    plan = {'sha': SHA, 'config': 'digest', 'clean': True, 'noop': noop,
            'counts': {'hosts': 0 if noop else 1, 'changed_tasks': 0, 'failed_tasks': 0},
            'extra_vars': {'app_apply_now': False}}
    assert not unchanged(plan)
    assert not nothing_to_apply(plan, SHA, 'digest', True)
