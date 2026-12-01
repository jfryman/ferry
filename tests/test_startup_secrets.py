"""Startup KV secrets never become files or unsafe diagnostic text."""
import json
import pytest
from ferry import cli
from ferry.credentials import OpenBao, OpenBaoSettings, CredentialError

NAMES = [('FERRY_GITHUB_APP_KEY_FILE', 'FERRY_GITHUB_APP_KEY', 'FERRY_GITHUB_APP_KEY_OPENBAO'),
         ('FERRY_WEBHOOK_SECRET_FILE', 'FERRY_WEBHOOK_SECRET', 'FERRY_WEBHOOK_SECRET_OPENBAO'),
         ('FERRY_GITLAB_TOKEN_FILE', 'FERRY_GITLAB_TOKEN', 'FERRY_GITLAB_TOKEN_OPENBAO')]

@pytest.mark.parametrize('names', NAMES)
@pytest.mark.parametrize('pair', [(0, 1), (0, 2), (1, 2)])
def test_exclusive(monkeypatch, names, pair):
    for n in names: monkeypatch.delenv(n, raising=False)
    for i in pair: monkeypatch.setenv(names[i], 'value')
    with pytest.raises(SystemExit) as e: cli._service_secret(*names)
    assert all(names[i] in str(e.value) for i in pair)

@pytest.mark.parametrize('missing', ['FERRY_OPENBAO_ADDR', 'FERRY_OPENBAO_JWT_FILE'])
def test_requires_settings(monkeypatch, missing):
    monkeypatch.setenv(NAMES[0][2], 'secret/data/app#key')
    monkeypatch.setenv('FERRY_OPENBAO_ADDR', 'https://bao.example.com')
    monkeypatch.setenv('FERRY_OPENBAO_JWT_FILE', '/jwt')
    monkeypatch.delenv(missing)
    with pytest.raises(SystemExit, match=missing): cli._service_secret(*NAMES[0])

@pytest.mark.parametrize('names', NAMES)
@pytest.mark.parametrize('status', [200, 403, 503])
def test_memory_only_revoke_and_safe_errors(monkeypatch, tmp_path, caplog, names, status):
    jwt = tmp_path / 'jwt'; jwt.write_text('workload-secret')
    calls = []
    def transport(method, url, headers, body):
        calls.append((method, url, headers))
        if url.endswith('/login'): return 200, b'{"auth":{"client_token":"login-secret"}}'
        if url.endswith('/revoke-self'): return 200, b'{}'
        if status != 200: return status, b'{"errors":["leak secret-value workload-secret login-secret"]}'
        return 200, json.dumps({'data': {'data': {'key': 'secret-value'}}}).encode()
    bao = OpenBao(OpenBaoSettings('https://bao.example.com', str(jwt)), transport)
    monkeypatch.setattr(cli, '_openbao', lambda: bao)
    monkeypatch.setenv('FERRY_OPENBAO_ADDR', bao.s.addr)
    monkeypatch.setenv('FERRY_OPENBAO_JWT_FILE', str(jwt))
    monkeypatch.setenv(names[2], 'secret/data/app#key')
    before = list(tmp_path.iterdir())
    if status == 200:
        assert cli._service_secret(*names)() == 'secret-value'
    else:
        with pytest.raises(CredentialError) as err: cli._service_secret(*names)
        assert cli._transient(err.value) == (status == 503)
        assert 'secret-value' not in str(err.value)
        assert 'workload-secret' not in str(err.value)
    assert calls[-1][1].endswith('/auth/token/revoke-self')
    assert calls[-1][2]['X-Vault-Token'] == 'login-secret'
    assert list(tmp_path.iterdir()) == before
    assert 'secret-value' not in caplog.text


def test_revoke_error_body_is_not_logged(monkeypatch, tmp_path, caplog):
    jwt = tmp_path / 'jwt'; jwt.write_text('workload-secret')
    def transport(method, url, headers, body):
        if url.endswith('/login'): return 200, b'{"auth":{"client_token":"login-secret"}}'
        if url.endswith('/revoke-self'): return 403, b'{"errors":["secret-value login-secret workload-secret"]}'
        return 200, b'{"data":{"data":{"key":"secret-value"}}}'
    bao = OpenBao(OpenBaoSettings('https://bao.example.com', str(jwt)), transport)
    monkeypatch.setattr(cli, '_openbao', lambda: bao)
    monkeypatch.setenv('FERRY_OPENBAO_ADDR', bao.s.addr)
    monkeypatch.setenv('FERRY_OPENBAO_JWT_FILE', str(jwt))
    monkeypatch.setenv(NAMES[0][2], 'secret/data/app#key')
    assert cli._service_secret(*NAMES[0])() == 'secret-value'
    assert "couldn't revoke" in caplog.text
    assert not any(value in caplog.text for value in ('secret-value', 'login-secret', 'workload-secret'))


@pytest.mark.parametrize('status', [401, 503])
def test_backend_startup_body_withheld(monkeypatch, caplog, status):
    from ferry.vcs.gitlab import GitLabError
    def fail(vcs):
        raise GitLabError(status, 'GET', '/user', 'upstream echoed secret-value')
    monkeypatch.setattr(cli, '_build_service', fail)
    waits = []
    with pytest.raises(GitLabError) as error:
        cli.build_service_with_retry(attempts=2, sleep=waits.append)
    assert 'secret-value' not in str(error.value) and 'secret-value' not in caplog.text
    assert len(waits) == (1 if status == 503 else 0)


def test_memory_only_secrets_are_redacted_from_job_output_and_failures(repo, tmp_path, monkeypatch, caplog):
    from ferry import config
    from ferry.service import Job
    from test_service import World
    world = World(repo, tmp_path / 'world')
    world.svc.startup_secret_values = ('kv-app-key', 'short', 'kv-token')
    red = world.svc._redactor(config.Config(), {})
    assert red.text('kv-app-key short kv-token') == '[REDACTED] [REDACTED] [REDACTED]'
    def fail(job):
        raise RuntimeError('upstream echoed short kv-token')
    monkeypatch.setattr(world.svc, '_plan_or_apply', fail)
    result = world.svc.run_job(Job('plan', 1, world.sha, 'pip'))
    assert 'short' not in result['error'] and 'kv-token' not in result['error']
    assert 'short' not in caplog.text and 'kv-token' not in caplog.text
