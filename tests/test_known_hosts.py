"""Host pins are repository policy, not change-controlled executor input."""
from pathlib import Path
import shlex
from unittest.mock import Mock
import pytest
from ferry import config
from ferry.ssh import known_hosts, host_key_env
from ferry.runner import AnsibleRunner, RunRequest
from ferry.executor import ExecutorRunner
from ferry.service import Job
from test_service import World, clean_run, git
from test_gitlab_service import World as GitLabWorld

CA = '@cert-authority *.example.com ssh-ed25519 AAAAexample host CA\r\n'

@pytest.mark.parametrize('path', ['/etc/ssh/known_hosts', '../pins', 'keys/../../pins', '', 7, 'keys\\pins'])
def test_invalid_paths(tmp_path, path):
    import yaml
    p = tmp_path / 'ferry.yaml'
    p.write_text(yaml.safe_dump({'ssh': {'known_hosts': path}}))
    with pytest.raises(ValueError, match='repository-relative'): config.load(p)


def test_unset_unchanged(tmp_path):
    assert known_hosts(config.Config(), tmp_path) == (None, None)
    assert host_key_env(None) == {}


def test_symlink_escape_refused(tmp_path):
    root = tmp_path / 'repo'; root.mkdir()
    (tmp_path / 'outside').write_text(CA)
    (root / 'pins').symlink_to(tmp_path / 'outside')
    cfg = config.Config(ssh=config.SSHConfig('pins'))
    with pytest.raises(ValueError, match='inside'): known_hosts(cfg, root)


def test_ca_file_unchanged_and_both_runners_receive_options(tmp_path):
    path = tmp_path / 'host keys'; path.write_bytes(CA.encode())
    cfg = config.Config(ssh=config.SSHConfig('host keys'))
    selected, text = known_hosts(cfg, tmp_path)
    assert selected == path and text.encode() == path.read_bytes()
    env = host_key_env(selected)
    assert env['ANSIBLE_HOST_KEY_CHECKING'] == 'True'
    options = shlex.split(env['ANSIBLE_SSH_COMMON_ARGS'])
    assert options == ['-o', f'UserKnownHostsFile={path}', '-o', 'GlobalKnownHostsFile=/dev/null',
                       '-o', 'StrictHostKeyChecking=yes']
    req = RunRequest('site.yml', 'inventory')
    assert AnsibleRunner(tmp_path, 'BUSY', env=env).job_env(req) == env
    assert ExecutorRunner('/unused', tmp_path, 'BUSY', env=env).request(req)['env'] == env


@pytest.mark.parametrize('backend', [World, GitLabWorld], ids=['github', 'gitlab'])
@pytest.mark.parametrize('missing', [False, True])
def test_service_uses_default_branch_before_credentials(repo, tmp_path, backend, missing):
    with (repo / 'ferry.yaml').open('a') as f: f.write('ssh:\n  known_hosts: pins\n')
    if not missing: (repo / 'pins').write_bytes(CA.encode())
    world = backend(repo, tmp_path / 'world', runs=(clean_run(),))
    # Change pins at PR head only. The main file stays authoritative.
    (repo / 'pins').write_text('attacker.example.com ssh-ed25519 AAAAattacker\n')
    git(repo, 'add', 'pins'); git(repo, 'commit', '-qm', 'change pins')
    world.sha = git(repo, 'rev-parse', 'HEAD')
    bare = tmp_path / 'world' / 'remote.git'
    git(repo, 'push', '-q', str(bare), 'HEAD:refs/heads/feature')
    ref = 'refs/pull/1/head' if backend is World else 'refs/merge-requests/1/head'
    git(bare, 'update-ref', ref, world.sha)
    bao = Mock(); world.svc.bao = bao
    job = Job('plan', 1, world.sha, 'pip' if backend is World else 'alice')
    if missing:
        with pytest.raises(ValueError, match='nonempty'): world.svc._plan_or_apply(job)
        assert bao.mock_calls == []
        assert not world.envs
    else:
        # No Bao needed to verify the selected environment at the actual runner seam.
        world.svc.bao = None
        world.svc._plan_or_apply(job)
        _, env = world.envs[-1]
        options = shlex.split(env['ANSIBLE_SSH_COMMON_ARGS'])
        selected = Path(options[1].split('=', 1)[1])
        assert selected.read_bytes() == CA.encode()
        assert 'attacker' not in selected.read_text()
        assert env['ANSIBLE_HOST_KEY_CHECKING'] == 'True'
