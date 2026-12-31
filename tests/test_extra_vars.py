"""Allowlisted plan data, never Ansible templates or controller settings."""
import json
import base64
import subprocess

import pytest

from ferry import config, extra_vars


@pytest.mark.parametrize("name", ["ansible_host", "ansible_connection", "ansible_anything", "ferry_defer",
    "hostvars", "groups", "group_names", "inventory_hostname", "playbook_dir", "omit", "vars", "bad-name", "0x", ""])
def test_config_refuses_control_names(tmp_path, name):
    path = tmp_path / "ferry.yaml"
    for data in ({"extra_vars": [name]}, {"playbooks": [{"name": "app", "path": "site.yml", "extra_vars": [name]}]}):
        path.write_text(json.dumps(data))
        with pytest.raises(ValueError, match="extra_vars"):
            config.load(path)


def test_config_is_off_by_default_and_per_project(tmp_path):
    path = tmp_path / "ferry.yaml"
    assert config.load(path).projects()[0].extra_vars == []
    path.write_text("playbooks: [{name: app, path: site.yml}]\n")
    baseline = config.load(path).digest()
    path.write_text("playbooks: [{name: app, path: site.yml, extra_vars: []}]\n")
    assert config.load(path).digest() == baseline
    path.write_text("playbooks: [{name: app, path: site.yml, extra_vars: [app_apply_now]}]\n")
    cfg = config.load(path)
    assert cfg.projects()[0].extra_vars == ["app_apply_now"] and cfg.digest() != baseline
    path.write_text(path.read_text() + "extra_vars: []\n")
    with pytest.raises(ValueError, match="put it on a named project"):
        config.load(path)


@pytest.mark.parametrize("raw", [["x={{ 6*7 }}"], ['{"x": [{"nested": "{% raw %}"}]}'],
    ['{"x": {"{# comment #}": 1}}'], ["@file"], ["x=1", '{"x": 2}'], ['{"x": 1, "x": 2}'],
    ['{"x": {"a": 1, "a": 2}}'], ["x=" + "a" * 4096], ['{"x": NaN}'], ['{"x": 1e999}']])
def test_plain_data_refusals(raw):
    with pytest.raises(ValueError):
        extra_vars.parse(raw)


def test_text_and_json_types():
    assert extra_vars.parse(["x=false"]) == {"x": "false"}
    value = extra_vars.parse(['{"x": false, "n": 3, "nested": [true, null, {"k": "text"}]}'])
    assert value == {"x": False, "n": 3, "nested": [True, None, {"k": "text"}]}
    with pytest.raises(ValueError, match="not allowed"):
        extra_vars.validate(value, ["x"])
    assert "x (boolean): false" in extra_vars.typed(value)


def test_reserved_name_snapshot_matches_installed_ansible():
    reserved = pytest.importorskip('ansible.vars.reserved')
    current = reserved.get_reserved_names(include_private=True)
    assert extra_vars._ANSIBLE_RESERVED_2_20 == current, (
        'Ansible reserved names changed: review ansible.vars.reserved and update '
        'the supported-version snapshot and refusal tests before upgrading the dependency')
    for name in current | {'__private', '__ansible_future'}:
        with pytest.raises(ValueError, match='extra_vars'):
            extra_vars.validate_names([name])


def test_real_ansible_preserves_accepted_odd_values_byte_for_byte(tmp_path):
    odd = ['100% literal', '{braces}', '# ordinary comment text', '$()', '"quoted" and \'quoted\'',
           'line one\nline two\n', 'caf\u00e9 \u96ea \U0001f680', r'back\slash\n', '!unsafe text',
           '{ {x} }', '__ansible_unsafe', 'long text ' + 'x' * 2048]
    data = {'odd_values': odd, 'odd_object': {'{ {key} }': '!unsafe text'},
            'typed_values': {'flag': False, 'integer': 3, 'fraction': 3.25, 'empty': None, 'array': [True]}}
    extra_vars.validate(data)
    checks = ['odd_values is sequence', 'odd_values is not string', 'odd_values is not mapping',
              f'odd_values | length == {len(odd)}', 'odd_object is mapping',
              '(odd_object.values() | list | first) is string',
              'typed_values is mapping', 'typed_values.flag is boolean', 'not typed_values.flag',
              'typed_values.integer is integer', 'typed_values.integer == 3',
              'typed_values.fraction is float', 'typed_values.fraction == 3.25',
              'typed_values.empty is none', 'typed_values.array is sequence',
              'typed_values.array | length == 1', 'typed_values.array[0] is boolean', 'typed_values.array[0]']
    for index, value in enumerate(odd):
        encoded = base64.b64encode(value.encode()).decode()
        checks.extend([f'odd_values[{index}] is string', f"(odd_values[{index}] | b64encode) == '{encoded}'"])
    for expression, value in [('odd_object.keys() | list | first', '{ {key} }'),
                              ('odd_object.values() | list | first', '!unsafe text')]:
        encoded = base64.b64encode(value.encode()).decode()
        checks.append(f"({expression} | b64encode) == '{encoded}'")
    playbook = tmp_path / 'odd-values.yml'
    playbook.write_text(json.dumps([{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                                    'tasks': [{'ansible.builtin.assert': {'that': checks}}]}]))
    with extra_vars.data_file(data) as filename:
        result = subprocess.run(['ansible-playbook', '--inventory', 'localhost,', str(playbook),
                                 '--extra-vars', '@' + filename], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_ansible_receives_data_from_file(tmp_path):
    playbook = tmp_path / "site.yml"
    playbook.write_text('''- hosts: localhost
  connection: local
  gather_facts: false
  tasks:
    - ansible.builtin.assert:
        that:
          - text_value is string
          - text_value == 'false'
          - bool_value is boolean
          - not bool_value
          - number_value == 3
          - nested_value[0].text == 'plain'
''')
    data = extra_vars.parse(["text_value=false", '{"bool_value": false, "number_value": 3, "nested_value": [{"text": "plain"}]}'])
    with extra_vars.data_file(data) as filename:
        result = subprocess.run(["ansible-playbook", "--inventory", "localhost,", str(playbook),
                                 "--extra-vars", "@" + filename], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    with pytest.raises(ValueError, match="template markers"):
        extra_vars.parse(['{"x": {"nested": "{{ 6*7 }}"}}'])
