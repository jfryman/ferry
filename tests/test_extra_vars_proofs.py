import subprocess
from pathlib import Path

import pytest

from ferry import config, extra_vars, render
from ferry.service import Service
from test_extra_vars_engine import setup
from test_engine import SHA, env


def test_deep_data_refused_before_execution():
    value = 'plain'
    for level in range(22):
        value = {'nested': value}
    with pytest.raises(ValueError, match='nested too deeply'):
        extra_vars.validate({'application_value': value})


@pytest.mark.parametrize('names', [['app', 'app'], 'app', None, ['app', 7]])
def test_project_allowlist_requires_unique_text_names(tmp_path, names):
    import json
    path = tmp_path / 'ferry.yaml'
    path.write_text(json.dumps({'playbooks': [{'name': 'site', 'path': 'site.yml', 'extra_vars': names}]}))
    with pytest.raises(ValueError, match='extra_vars'):
        config.load(path)


@pytest.mark.parametrize('value', [None, {}, [], {'app_apply_now': '{{ 6*7 }}'}, {'ansible_connection': 'local'}])
def test_malformed_saved_variables_refused_before_apply_runner(env, value):
    cfg, vcs, runner, engine = setup(env)
    plan = engine.plan(1, SHA, 'pip', extra_vars={'app_apply_now': False}).extra
    vcs.post_note(1, render.marker('plan', dict(plan, extra_vars=value), engine.marker_key))
    out = engine.apply(1, SHA, 'pip')
    assert not out.ok and len(runner.requests) == 1
    assert any("extra variables can't be read" in reason for reason in out.reasons)


def test_private_file_removed_when_runner_raises(env):
    cfg, vcs, runner, engine = setup(env)
    paths = []
    def fail(request):
        path = Path(request.extra_vars_file)
        assert path.stat().st_mode & 0o777 == 0o600
        paths.append(path)
        raise RuntimeError('example runner failure')
    runner.run = fail
    with pytest.raises(RuntimeError, match='example runner failure'):
        engine.plan(1, SHA, 'pip', extra_vars={'app_apply_now': False})
    assert len(paths) == 1 and not paths[0].exists() and not paths[0].parent.exists()


def test_long_project_name_does_not_hide_required_action(env):
    cfg, vcs, runner, engine = setup(env, named=True)
    cfg.playbooks[0].name = 'project_' + 'x' * 90
    assert engine.plan(1, SHA, 'pip', extra_vars={'app_apply_now': True}).ok
    assert engine.apply(1, SHA, 'pip').ok
    class Capture:
        def _status(self, sha, action, inventory, state, description):
            self.description, self.status = description, state
    capture = Capture()
    assert not Service._project_apply_status(capture, engine, 1, SHA, 'homelab')
    assert capture.status == 'failure' and len(capture.description) <= 140
    assert 'extra variables used; plain plan and apply required' in capture.description


def test_false_and_zero_cannot_replace_a_pinned_plan(env):
    cfg, vcs, runner, engine = setup(env)
    engine.marker_key = None
    plan = engine.plan(1, SHA, 'pip', extra_vars={'app_apply_now': False}).extra
    changed = dict(plan, extra_vars={'app_apply_now': 0})
    vcs.post_note(1, render.marker('plan', changed))
    out = engine.apply(1, SHA, 'pip', expected_plan=plan)
    assert not out.ok and len(runner.requests) == 1
    assert any('plan changed since' in reason for reason in out.reasons)


def test_explicit_unaffected_project_with_extra_vars_never_auto_passes(env):
    cfg, vcs, runner, engine = setup(env, named=True)
    vcs.files[1] = ['README.md']
    out = engine.plan(1, SHA, 'pip', playbook='site', extra_vars={'app_apply_now': True})
    assert out.ok and out.extra['noop']
    assert not engine.project_gate(1, SHA, 'homelab')[0]
    assert engine.apply(1, SHA, 'pip', playbook='site').ok
    assert not engine.project_gate(1, SHA, 'homelab')[0]
    assert engine.plan(1, SHA, 'pip', playbook='site').ok
    assert engine.project_gate(1, SHA, 'homelab')[0]


def test_real_ansible_220_interprets_unvalidated_template_file(tmp_path):
    playbook = tmp_path / 'site.yml'
    playbook.write_text('''- hosts: localhost
  connection: local
  gather_facts: false
  tasks:
    - ansible.builtin.assert:
        that:
          - application_value == 42
          - application_value is number
''')
    data = tmp_path / 'unvalidated-example.json'
    data.write_text('{"application_value": "{{ 6*7 }}"}')
    result = subprocess.run(['ansible-playbook', '--inventory', 'localhost,', str(playbook),
                             '--extra-vars', '@' + str(data)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
