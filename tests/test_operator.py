"""The operator refuses unpublished/dirty code before asking for any credential."""
import subprocess
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pytest
from ferry.operator import OperatorError, verified_sha


def git(path, *args):
    return subprocess.run(['git', *args], cwd=path, check=True, capture_output=True, text=True).stdout.strip()


def repository(tmp_path):
    remote = tmp_path / 'remote.git'
    git(tmp_path, 'init', '--bare', str(remote))
    local = tmp_path / 'local'
    git(tmp_path, 'clone', str(remote), str(local))
    git(local, 'config', 'user.email', 'operator@example.com')
    git(local, 'config', 'user.name', 'Operator')
    (local / 'site.yml').write_text('[]\n')
    git(local, 'add', '.')
    git(local, 'commit', '-m', 'initial')
    git(local, 'push', 'origin', 'HEAD')
    return local


def test_clean_remote_sha(tmp_path):
    repo = repository(tmp_path)
    assert verified_sha(repo) == git(repo, 'rev-parse', 'HEAD')


def test_untracked_and_dirty_refused(tmp_path):
    repo = repository(tmp_path)
    (repo / 'untracked').write_text('not reviewed')
    with pytest.raises(OperatorError, match='dirty'):
        verified_sha(repo)
    (repo / 'untracked').unlink()
    (repo / 'site.yml').write_text('changed')
    with pytest.raises(OperatorError, match='dirty'):
        verified_sha(repo)


def test_unpublished_commit_refused(tmp_path):
    repo = repository(tmp_path)
    (repo / 'site.yml').write_text('new')
    git(repo, 'commit', '-am', 'unpublished')
    with pytest.raises(OperatorError, match='not on origin'):
        verified_sha(repo)


def test_deleted_remote_branch_not_trusted(tmp_path):
    repo = repository(tmp_path)
    git(repo, 'checkout', '-b', 'temporary')
    (repo / 'site.yml').write_text('new')
    git(repo, 'commit', '-am', 'temporary')
    git(repo, 'push', 'origin', 'temporary')
    git(repo, 'push', 'origin', '--delete', 'temporary')
    with pytest.raises(OperatorError, match='not on origin'):
        verified_sha(repo)


@pytest.mark.parametrize('exit_code', [0, 7])
@pytest.mark.parametrize('output_kind', ['normal', 'short-multiline', 'overflow'])
def test_operator_redacts_both_streams_and_preserves_exit(tmp_path, monkeypatch, capsys, exit_code, output_kind):
    import json
    import time
    from types import SimpleNamespace
    import ferry.operator as operator
    repo = repository(tmp_path)
    (repo/'ferry.yaml').write_text('inventories:\n  - name: demo\n    path: inventory\n')
    (repo/'inventory').write_text('web-1\ndb\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'config')
    git(repo, 'push', 'origin', 'HEAD')
    binary = tmp_path/'bin'
    binary.mkdir()
    executable = binary/'ansible-playbook'
    password = 'abc' if output_kind == 'short-multiline' else 'vault-output-123'
    cert = 'line1\nline2' if output_kind == 'short-multiline' else 'certificate-output-456'
    body = 'import sys\nprint('+repr(password)+')\nprint('+repr(cert)+', file=sys.stderr)\n'
    if output_kind == 'overflow':
        body += 'print("x" * (2*1024*1024))\n'
    executable.write_text('#!/usr/bin/env python3\n'+body+'sys.exit('+str(exit_code)+')\n')
    executable.chmod(0o755)
    monkeypatch.setenv('PATH', str(binary)+':'+__import__('os').environ['PATH'])
    monkeypatch.setattr(operator, 'ferry_ansible_env', lambda *args: {})
    import os
    import stat
    real_open = os.open
    observed_modes = []

    def check_open(path, flags, mode=0o777, **kwargs):
        fd = real_open(path, flags, mode, **kwargs)
        if isinstance(path, Path) and path.name == 'vault-password':
            observed_modes.append((stat.S_IMODE(os.fstat(fd).st_mode),
                                   stat.S_IMODE(path.parent.stat().st_mode)))
        return fd

    monkeypatch.setattr(operator.os, 'open', check_open)
    requests = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, *args):
            return json.dumps(dict(run_id='a'*32, certificate=cert,
                vault_password=password, lease_expires_at=time.time()+300,
                known_hosts=None, inventory_path='inventory')).encode()
    class Opener:
        def open(self, request, **kw):
            if request.get_method() == "GET":
                return closing(BytesIO(b'{"api":2,"version":"0.5.0","features":["run.tags","run.skip_tags","run.limit_checked","run.known_hosts"]}'))
            requests.append(json.loads(request.data))
            return Response()
    monkeypatch.setattr(operator.urllib.request, 'build_opener', lambda *args: Opener())
    args = SimpleNamespace(repo=repo, service='http://localhost:18080', insecure_http=False,
        playbook='site.yml', token_command='printf identity-test', inventory='demo', limit=None, apply=False)
    assert operator.run(args) == exit_code
    assert observed_modes == [(0o600, 0o700)]
    out = capsys.readouterr()
    assert password not in out.out and cert not in out.out and not out.err
    if output_kind == 'overflow':
        assert 'output truncated' in out.out and len(out.out) < 512
    else:
        assert out.out.count('[REDACTED]') == 2
    assert requests[0]['playbook'] == 'site.yml'
    assert requests[-1]['ok'] == (exit_code == 0)


def run_operator(tmp_path, monkeypatch, body, extra_bin=None, opener=None, **overrides):
    """Run operator.run against a fake service and a fake ansible-playbook (a Python body)."""
    import json
    import time
    from types import SimpleNamespace
    import ferry.operator as operator
    repo = repository(tmp_path)
    (repo/'ferry.yaml').write_text('inventories:\n  - name: demo\n    path: inventory\n')
    (repo/'inventory').write_text('web-1\ndb\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'config')
    git(repo, 'push', 'origin', 'HEAD')
    binary = tmp_path/'bin'
    binary.mkdir()
    executable = binary/'ansible-playbook'
    executable.write_text('#!/usr/bin/env python3\nimport os, sys\n' + body)
    executable.chmod(0o755)
    for name, script in (extra_bin or {}).items():
        (binary/name).write_text(script)
        (binary/name).chmod(0o755)
    monkeypatch.setenv('PATH', str(binary)+':'+__import__('os').environ['PATH'])
    monkeypatch.setattr(operator, 'ferry_ansible_env', lambda *args: {})
    requests = []
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, *args):
            return json.dumps(dict(run_id='a'*32, certificate='cert-test-only', vault_password='',
                lease_expires_at=time.time()+300, known_hosts=overrides.get('known_hosts'), inventory_path='inventory',
                tags=overrides.get('tags'), skip_tags=overrides.get('skip_tags'), limit_hosts=overrides.get('limit_hosts'))).encode()
    class Opener:
        def open(self, request, **kw):
            if request.get_method() == "GET":
                return closing(BytesIO(b'{"api":2,"version":"0.5.0","features":["run.tags","run.skip_tags","run.limit_checked","run.known_hosts"]}'))
            requests.append(json.loads(request.data))
            return Response()
    monkeypatch.setattr(operator.urllib.request, 'build_opener', lambda *args: opener or Opener())
    args = dict(repo=repo, service='http://localhost:18080', insecure_http=False, no_host_key_checking=False,
                playbook='site.yml', token_command='printf identity-test', inventory='demo', limit=None,
                apply=False, reason=None)
    args.update(overrides)
    return operator.run(SimpleNamespace(**args)), requests


@pytest.mark.parametrize('insecure_http,no_hkc,expected', [
    (False, False, 'True'), (True, False, 'True'), (False, True, 'False'), (True, True, 'False')])
def test_host_key_checking_is_its_own_flag(tmp_path, monkeypatch, capsys, insecure_http, no_hkc, expected):
    rc, _ = run_operator(tmp_path, monkeypatch, 'print("HKC=" + os.environ["ANSIBLE_HOST_KEY_CHECKING"])\n',
                         insecure_http=insecure_http, no_host_key_checking=no_hkc)
    assert rc == 0
    assert f'HKC={expected}' in capsys.readouterr().out


@pytest.mark.parametrize('reason', [None, 'restore DNS after failed upgrade'])
def test_reason_is_sent_to_the_service(tmp_path, monkeypatch, capsys, reason):
    rc, requests = run_operator(tmp_path, monkeypatch, 'sys.exit(0)\n', reason=reason)
    assert rc == 0
    assert requests[0]['reason'] == reason


def test_ssh_keygen_failure_is_a_clean_error(tmp_path, monkeypatch):
    import ferry.operator as operator
    keygen = '#!/bin/sh\necho "No user exists for uid 4242" >&2\nexit 255\n'
    with pytest.raises(operator.OperatorError) as e:
        run_operator(tmp_path, monkeypatch, 'sys.exit(0)\n', extra_bin={'ssh-keygen': keygen})
    assert str(e.value) == "couldn't generate a key (ssh-keygen exit 255): No user exists for uid 4242"


def http_error(code, ctype, body):
    import io
    import urllib.error
    from email.message import Message
    headers = Message()
    if ctype:
        headers['Content-Type'] = ctype
    return urllib.error.HTTPError('https://ferry.example.com/api/runs', code, 'x', headers, io.BytesIO(body))


@pytest.mark.parametrize('ctype,body,expected', [
    ('application/json', b'{"error": "apply requires the main head (abc): merge and pull, then retry"}',
     'apply requires the main head (abc): merge and pull, then retry'),
    ('application/json', b'{"error": "inventory\\nlocked\\u001b[2J"}', 'inventory locked [2J'),
    ('application/json', b'{"error": "' + b'x' * 1000 + b'"}', 'x' * 300),
    ('text/html', b'<html>proxy error</html>', None),
    ('application/json', b'not json', None),
    ('application/json', b'{"error": 7}', None),
    (None, b'{"error": "no content type"}', None),
])
def test_refusal_reason(ctype, body, expected):
    from ferry.operator import refusal_reason
    assert refusal_reason(http_error(409, ctype, body)) == expected


def test_refusal_reason_reaches_the_operator(tmp_path, monkeypatch):
    import ferry.operator as operator
    class Refusing:
        def open(self, request, **kw):
            if request.get_method() == 'GET':
                return closing(BytesIO(b'{"api":2,"version":"0.5.0","features":["run.tags","run.skip_tags","run.limit_checked","run.known_hosts"]}'))
            raise http_error(409, 'application/json', b'{"error": "inventory locked"}')
    with pytest.raises(operator.OperatorError) as e:
        run_operator(tmp_path, monkeypatch, 'sys.exit(0)\n', opener=Refusing())
    assert str(e.value) == 'service refused request (HTTP 409): inventory locked'


def test_tags_are_one_argv_value_and_exact_request(tmp_path, monkeypatch, capsys):
    tags = 'setup,web.deploy,cache-v2,setup'
    rc, requests = run_operator(tmp_path, monkeypatch,
        'import json\nprint(json.dumps(sys.argv[1:]))\n', tags=tags)
    assert rc == 0
    import json
    argv = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert argv[argv.index('--tags')+1] == tags
    assert requests[0]['tags'] == tags


@pytest.mark.parametrize('tags', ['', ',web', 'web,', 'web,,db', 'web db', '--check', 'web;id',
                                   'web\n', 'wéb', 'x'*1025, ['web'], 7])
def test_invalid_tags_refused_before_git_or_credentials(tags):
    from types import SimpleNamespace
    from ferry.operator import run
    with pytest.raises(OperatorError, match='tags must'):
        run(SimpleNamespace(tags=tags))


def test_tags_select_only_tagged_task_real_ansible(tmp_path, monkeypatch, capsys):
    import ferry.operator as operator
    import shutil
    import sys
    real_ansible = shutil.which('ansible-playbook') or str(Path(sys.executable).parent/'ansible-playbook')
    assert Path(real_ansible).is_file(), 'ansible-playbook is required for this integration test'
    original = operator.subprocess.Popen
    # Exercise the real CLI-built argv with a local, no-credential playbook. The fake service
    # remains the boundary fixture; no hosts or external identity/signing services are needed.
    def launch(cmd, **kw):
        repo = Path(kw['cwd'])
        (repo/'site.yml').write_text('''- hosts: localhost
  gather_facts: false
  connection: local
  tasks:
    - name: selected-task
      ansible.builtin.debug:
        msg: SELECTED_TAG_TASK
      tags: chosen
    - name: unselected-task
      ansible.builtin.debug:
        msg: UNSELECTED_TAG_TASK
      tags: other
''')
        (repo/'inventory').write_text('localhost ansible_connection=local\n')
        # run_operator installs its fake on PATH; use the real test-env executable instead.
        cmd = [real_ansible, *cmd[1:]]
        return original(cmd, **kw)
    # Only intercept the Ansible subprocess, not git/token/keygen, which also use Popen.
    def selective(cmd, **kw):
        return launch(cmd, **kw) if cmd[0] == 'ansible-playbook' else original(cmd, **kw)
    monkeypatch.setattr(operator.subprocess, 'Popen', selective)
    rc, requests = run_operator(tmp_path, monkeypatch, 'sys.exit(99)\n', tags='chosen')
    assert rc == 0
    out = capsys.readouterr().out
    assert 'SELECTED_TAG_TASK' in out
    assert 'UNSELECTED_TAG_TASK' not in out and 'unselected-task' not in out
    assert requests[0]['tags'] == 'chosen'


@pytest.mark.parametrize('confirmation', [None, 'other'])
def test_unconfirmed_tags_finish_failed_without_ansible(tmp_path, monkeypatch, confirmation):
    import json
    import ferry.operator as operator
    requests = []
    key_paths = []
    original = operator.subprocess.Popen
    def launch(cmd, **kw):
        assert cmd[0] != 'ansible-playbook'
        if cmd[0] == 'ssh-keygen':
            key_paths.append(Path(cmd[-1]))
        return original(cmd, **kw)
    monkeypatch.setattr(operator.subprocess, 'Popen', launch)
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, *args):
            result = {'run_id': 'a'*32}
            if confirmation is not None:
                result['tags'] = confirmation
            return json.dumps(result).encode()
    class Opener:
        def open(self, request, **kw):
            if request.get_method() == 'GET':
                return closing(BytesIO(b'{"api":2,"version":"0.5.0","features":["run.tags","run.skip_tags","run.limit_checked","run.known_hosts"]}'))
            requests.append((request.full_url, json.loads(request.data)))
            return Response()
    with pytest.raises(OperatorError, match='service did not record --tags'):
        run_operator(tmp_path, monkeypatch, 'sys.exit(99)\n', opener=Opener(), tags='x')
    assert requests[-1][0].endswith('/finish')
    assert requests[-1][1]['ok'] is False
    assert key_paths and all(not key.exists() for key in key_paths)


def test_skip_tags_are_one_argv_value_and_exact_request(tmp_path, monkeypatch, capsys):
    tags = 'setup,web.deploy,cache-v2,setup'
    rc, requests = run_operator(tmp_path, monkeypatch,
        'import json\nprint(json.dumps(sys.argv[1:]))\n', skip_tags=tags)
    assert rc == 0
    import json
    argv = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert argv[argv.index('--skip-tags')+1] == tags
    assert requests[0]['skip_tags'] == tags


@pytest.mark.parametrize('tags', ['', ',web', 'web,', 'web,,db', 'web db', '--check', 'web;id',
                                   'web\n', 'wéb', 'x'*1025, ['web'], 7])
def test_invalid_skip_tags_refused_before_git_or_credentials(tags):
    from types import SimpleNamespace
    from ferry.operator import run
    with pytest.raises(OperatorError, match='tags must'):
        run(SimpleNamespace(skip_tags=tags))


@pytest.mark.parametrize('confirmation', [None, 'other'])
def test_unconfirmed_skip_tags_finish_failed_without_ansible(tmp_path, monkeypatch, confirmation):
    import json
    import ferry.operator as operator
    requests = []
    key_paths = []
    original = operator.subprocess.Popen
    def launch(cmd, **kw):
        assert cmd[0] != 'ansible-playbook'
        if cmd[0] == 'ssh-keygen':
            key_paths.append(Path(cmd[-1]))
        return original(cmd, **kw)
    monkeypatch.setattr(operator.subprocess, 'Popen', launch)
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, *args):
            result = {'run_id': 'a'*32}
            if confirmation is not None:
                result['skip_tags'] = confirmation
            return json.dumps(result).encode()
    class Opener:
        def open(self, request, **kw):
            if request.get_method() == 'GET':
                return closing(BytesIO(b'{"api":2,"version":"0.5.0","features":["run.tags","run.skip_tags","run.known_hosts"]}'))
            requests.append((request.full_url, json.loads(request.data)))
            return Response()
    with pytest.raises(OperatorError, match='service did not record --skip-tags'):
        run_operator(tmp_path, monkeypatch, 'sys.exit(99)\n', opener=Opener(), skip_tags='x')
    assert requests[-1][0].endswith('/finish')
    assert requests[-1][1]['ok'] is False
    assert key_paths and all(not key.exists() for key in key_paths)


@pytest.mark.parametrize('both', [False, True])
def test_skip_tags_real_ansible(tmp_path, monkeypatch, capsys, both):
    import ferry.operator as operator
    import shutil
    real_ansible = shutil.which('ansible-playbook')
    original = operator.subprocess.Popen
    def launch(cmd, **kw):
        if cmd[0] == 'ansible-playbook':
            repo = Path(kw['cwd'])
            (repo/'site.yml').write_text("- hosts: localhost\n  gather_facts: false\n  connection: local\n  tasks:\n    - debug: {msg: KEEP_TASK}\n      tags: [chosen]\n    - debug: {msg: SKIP_TASK}\n      tags: [chosen, omitted]\n")
            (repo/'inventory').write_text('localhost ansible_connection=local\n')
            cmd = [real_ansible, *cmd[1:]]
        return original(cmd, **kw)
    monkeypatch.setattr(operator.subprocess, 'Popen', launch)
    rc, requests = run_operator(tmp_path, monkeypatch, 'sys.exit(99)\n',
                                skip_tags='omitted', tags='chosen' if both else None)
    assert rc == 0
    out = capsys.readouterr().out
    assert 'KEEP_TASK' in out and 'SKIP_TASK' not in out
    assert requests[0]['skip_tags'] == 'omitted'


def test_omitted_skip_tags_not_sent_to_older_service(tmp_path, monkeypatch):
    rc, requests = run_operator(tmp_path, monkeypatch, 'sys.exit(0)\n')
    assert rc == 0 and 'skip_tags' not in requests[0]


@pytest.mark.parametrize('limit', ['', '@file', '{{value}}', 'web db', 'web"', 'web`', '<web', '-web', 'x'*257, ['web'], 7])
def test_invalid_limit_before_git_or_credentials(limit):
    from types import SimpleNamespace
    from ferry.operator import run
    with pytest.raises(OperatorError, match='invalid --limit'):
        run(SimpleNamespace(limit=limit))


@pytest.mark.parametrize('pattern,hosts', [('web-1', ['web-1']), ('web-1,db', ['db', 'web-1'])])
def test_checked_limit_request_and_argv(tmp_path, monkeypatch, capsys, pattern, hosts):
    import ferry.operator as operator
    from ferry.limits import Resolved
    def resolve(runner, inventory, pattern, scope, name):
        assert inventory == 'inventory' and name == 'demo'
        assert not runner.inherit_env and Path(runner.env['ANSIBLE_CONFIG']).name == 'ansible.cfg'
        assert 'ANSIBLE_PRIVATE_KEY_FILE' not in runner.env
        return Resolved(pattern, hosts=hosts)
    monkeypatch.setattr(operator.limits, 'resolve', resolve)
    rc, requests = run_operator(tmp_path, monkeypatch, 'import json\nprint(json.dumps(sys.argv[1:]))\n',
                                limit=pattern, limit_hosts=hosts)
    import json
    argv = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert rc == 0 and argv[argv.index('--limit')+1] == pattern
    assert requests[0]['limit_hosts'] == hosts
    assert requests[0]['limit_inventory_path'] == 'inventory'
    assert requests[0]['inventory'] == 'demo'


def test_zero_match_never_requests_credentials_or_launches_target(tmp_path, monkeypatch):
    import ferry.operator as operator
    from ferry.limits import Resolved
    monkeypatch.setattr(operator.limits, 'resolve', lambda *a: Resolved('missing', refusal='matches no host'))
    original = operator.subprocess.Popen
    def launch(cmd, **kw):
        assert cmd[0] not in ('ssh-keygen', 'printf', 'ansible-playbook')
        return original(cmd, **kw)
    monkeypatch.setattr(operator.subprocess, 'Popen', launch)
    with pytest.raises(OperatorError, match='matches no host'):
        run_operator(tmp_path, monkeypatch, 'sys.exit(99)\n', limit='missing')


@pytest.mark.parametrize('pattern,expected', [('web-1', ['web-1']), ('web-1,db', ['db', 'web-1']), ('missing', [])])
def test_operator_resolver_real_ansible(tmp_path, monkeypatch, pattern, expected):
    import ferry.operator as operator
    from ferry.runner import AnsibleRunner
    (tmp_path/'inventory').write_text('web-1\ndb\n')
    (tmp_path/'ansible.cfg').write_text('[defaults]\n')
    runner = AnsibleRunner(tmp_path, 'BUSY', echo=lambda line: None, inherit_env=False,
                           env={'PATH': __import__('os').environ['PATH'], 'HOME': str(tmp_path),
                                'ANSIBLE_CONFIG': str(tmp_path/'ansible.cfg')})
    res = operator.limits.resolve(runner, 'inventory', pattern, None, 'demo')
    assert res.hosts == expected
    assert bool(res.refusal) == (not expected)


def test_zero_match_real_resolution_never_mints(tmp_path, monkeypatch):
    import ferry.operator as operator
    import shutil
    real_ansible = shutil.which('ansible-playbook')
    resolve = operator.limits.resolve
    original = operator.subprocess.Popen
    def launch(cmd, **kw):
        assert cmd[0] not in ('ssh-keygen', 'printf', 'ansible-playbook')
        if cmd[0] == real_ansible:
            assert any(str(x).endswith('resolve_limit.yml') for x in cmd)
        return original(cmd, **kw)
    def real_resolve(runner, *args):
        runner.bin = real_ansible
        return resolve(runner, *args)
    monkeypatch.setattr(operator.limits, 'resolve', real_resolve)
    monkeypatch.setattr(operator.subprocess, 'Popen', launch)
    with pytest.raises(OperatorError, match='matches no host'):
        run_operator(tmp_path, monkeypatch, 'sys.exit(99)\n', limit='missing')


@pytest.mark.parametrize('confirmation', [None, ['db']])
def test_unconfirmed_checked_limit_cleans_up(tmp_path, monkeypatch, confirmation):
    import json
    import ferry.operator as operator
    from ferry.limits import Resolved
    monkeypatch.setattr(operator.limits, 'resolve', lambda *a: Resolved('web-1', hosts=['web-1']))
    requests, keys = [], []
    original = operator.subprocess.Popen
    def launch(cmd, **kw):
        assert cmd[0] != 'ansible-playbook'
        if cmd[0] == 'ssh-keygen':
            keys.append(Path(cmd[-1]))
        return original(cmd, **kw)
    monkeypatch.setattr(operator.subprocess, 'Popen', launch)
    class Opener:
        def open(self, request, **kw):
            if request.get_method() == 'GET':
                return closing(BytesIO(b'{"api":3,"version":"0.7.0","features":["run.limit_checked","run.known_hosts"]}'))
            requests.append((request.full_url, json.loads(request.data)))
            return closing(BytesIO(json.dumps(dict(run_id='a'*32, known_hosts=None, inventory_path='inventory',
                                                   limit_hosts=confirmation)).encode()))
    with pytest.raises(OperatorError, match='did not confirm checked --limit'):
        run_operator(tmp_path, monkeypatch, 'sys.exit(99)\n', opener=Opener(), limit='web-1')
    assert requests[-1][0].endswith('/finish') and requests[-1][1]['ok'] is False
    assert keys and all(not key.exists() for key in keys)


@pytest.mark.parametrize('lab_flag', [False, True])
def test_trusted_pins_pass_to_local_ssh_unchanged(tmp_path, monkeypatch, capsys, lab_flag):
    from ferry.operator import OperatorError
    ca = '@cert-authority *.example.com ssh-ed25519 AAAAexample CA\r\n'
    body = '''import shlex
from pathlib import Path
args = shlex.split(os.environ['ANSIBLE_SSH_COMMON_ARGS'])
pins = Path(args[1].split('=', 1)[1])
assert pins.read_bytes() == ''' + repr(ca.encode()) + '''
assert 'GlobalKnownHostsFile=/dev/null' in args
assert 'StrictHostKeyChecking=yes' in args
assert os.environ['ANSIBLE_HOST_KEY_CHECKING'] == 'True'
print('pinned host CA verified')
'''
    if lab_flag:
        with pytest.raises(OperatorError, match='conflicts with configured ssh.known_hosts'):
            run_operator(tmp_path, monkeypatch, 'sys.exit(99)\n', known_hosts=ca,
                         no_host_key_checking=True)
    else:
        rc, requests = run_operator(tmp_path, monkeypatch, body, known_hosts=ca)
        assert rc == 0
        assert 'pinned host CA verified' in capsys.readouterr().out
        assert requests[-1]['ok'] is True


def test_run_generates_the_key_type_the_service_advertises(tmp_path, monkeypatch):
    """A service configured for P-384 gets a P-384 key from `ferry run`; the cert sits next to it."""
    import json
    import time
    seen = {}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, *args):
            return json.dumps(dict(run_id='a'*32, certificate='cert-test-only', vault_password='',
                lease_expires_at=time.time()+300, known_hosts=None, inventory_path='inventory')).encode()

    class Opener:
        def open(self, request, **kw):
            if request.get_method() == "GET":
                return closing(BytesIO(json.dumps(dict(api=6, version='0.13.0', features=[
                    'run.known_hosts', 'run.ssh_key_types'], ssh_key_types=['ecdsa-p384', 'ed25519'])).encode()))
            data = json.loads(request.data)
            seen.setdefault('public_key', data.get('public_key'))
            return Response()

    body = 'print(os.environ.get("ANSIBLE_PRIVATE_KEY_FILE", "")); sys.exit(0)\n'
    code, _ = run_operator(tmp_path, monkeypatch, body, opener=Opener())
    assert code == 0
    assert seen['public_key'].startswith('ecdsa-sha2-nistp384 ')
