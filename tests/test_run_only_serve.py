"""Explicit run-only startup, trusted config source and absent webhook route."""
import http.client
import threading
from http.server import ThreadingHTTPServer
from unittest.mock import Mock

import pytest
from ferry import cli
from ferry.service import make_handler
from ferry.workspace import Workspace


@pytest.fixture
def run_only_env(tmp_path, monkeypatch):
    for key in tuple(__import__('os').environ):
        if key.startswith('FERRY_'):
            monkeypatch.delenv(key)
    token = tmp_path/'read-token'
    token.write_text('example-read-token')
    jwt = tmp_path/'identity.jwt'
    jwt.write_text('example-workload-identity')
    values = dict(FERRY_MODE='run-only', FERRY_LOCK_DB=str(tmp_path/'state.db'),
        FERRY_WORKDIR=str(tmp_path/'work'), FERRY_RUN_REPO_URL='https://github.com/example/playbooks.git',
        FERRY_RUN_REPO_TOKEN_FILE=str(token), FERRY_DEFAULT_BRANCH='main',
        FERRY_RUN_OIDC_ISSUER='https://identity.example.com', FERRY_RUN_OIDC_AUDIENCE='operators',
        FERRY_RUN_ALLOWED_SUBJECTS='operator-example', FERRY_OPENBAO_ADDR='https://bao.example.com',
        FERRY_OPENBAO_JWT_FILE=str(jwt))
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    trusted = tmp_path/'main'
    trusted.mkdir()
    (trusted/'ferry.yaml').write_text('inventories:\n  - name: staging\n    path: inventory\n')
    main = Mock(return_value=(trusted, 'a'*40))
    monkeypatch.setattr(Workspace, 'main', main)
    return token, trusted, main


def test_explicit_mode_needs_no_app_or_webhook_secret(run_only_env):
    token, _, main = run_only_env
    svc = cli.build_service()
    assert svc.settings.mode == 'run-only' and svc.runs is not None
    assert svc.vcs is None and svc.secret == b''
    main.assert_called_once_with('main')
    assert svc.workspace._tok() == 'example-read-token'
    token.write_text('rotated-example-token')
    assert svc.workspace._tok() == 'rotated-example-token'


@pytest.mark.parametrize('name', ['FERRY_LOCK_DB', 'FERRY_RUN_REPO_URL', 'FERRY_RUN_REPO_TOKEN_FILE',
    'FERRY_DEFAULT_BRANCH', 'FERRY_RUN_OIDC_ISSUER', 'FERRY_RUN_OIDC_AUDIENCE',
    'FERRY_RUN_ALLOWED_SUBJECTS', 'FERRY_OPENBAO_ADDR', 'FERRY_OPENBAO_JWT_FILE'])
def test_missing_setting_fails_startup(run_only_env, monkeypatch, name):
    monkeypatch.delenv(name)
    with pytest.raises(SystemExit, match=name):
        cli.build_service()


def test_absent_mode_does_not_silently_enable_run_only(run_only_env, monkeypatch):
    monkeypatch.delenv('FERRY_MODE')
    with pytest.raises(SystemExit, match='FERRY_GITHUB_APP_ID'):
        cli.build_service()


@pytest.mark.parametrize('url', ['http://example.com/repo', 'https://user:secret@example.com/repo',
                                'https://example.com/repo?token=secret', 'file:///tmp/repo'])
def test_unsafe_remote_refused(run_only_env, monkeypatch, url):
    monkeypatch.setenv('FERRY_RUN_REPO_URL', url)
    with pytest.raises(SystemExit, match='must be HTTPS'):
        cli.build_service()


@pytest.mark.parametrize('failure', ['missing', 'empty'])
def test_token_file_unusable_fails_startup(run_only_env, failure):
    token, _, _ = run_only_env
    token.unlink() if failure == 'missing' else token.write_text('')
    with pytest.raises(ValueError, match='FERRY_RUN_REPO_TOKEN_FILE'):
        cli.build_service()


def test_unavailable_trusted_config_fails_startup(run_only_env):
    run_only_env[2].side_effect = RuntimeError('unavailable')
    with pytest.raises(RuntimeError):
        cli.build_service()


def test_missing_ferry_yaml_fails_startup(run_only_env):
    (run_only_env[1]/'ferry.yaml').unlink()
    with pytest.raises(ValueError, match="requires default-branch ferry.yaml"):
        cli.build_service()


def test_drift_is_not_a_run_only_feature(run_only_env, monkeypatch):
    monkeypatch.setenv('FERRY_DRIFT_INTERVAL_HOURS', '1')
    with pytest.raises(SystemExit, match='drift is unavailable'):
        cli.build_service()


def test_webhook_not_mounted_and_api_still_authenticates(run_only_env):
    svc = cli.build_service()
    svc.receive = Mock(side_effect=AssertionError('webhook intake must not be called'))
    server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(svc))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for path, expected in [('/webhook', 404), ('/api/runs', 401)]:
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            conn.request('POST', path, b'{}')
            response = conn.getresponse()
            assert response.status == expected
            response.read()
            conn.close()
        for path in ('/healthz', '/metrics', '/jobs'):
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
            conn.request('GET', path)
            response = conn.getresponse()
            assert response.status == 200
            response.read()
            conn.close()
        svc.receive.assert_not_called()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_run_only_does_not_start_webhook_workers(run_only_env, monkeypatch):
    from ferry import service
    svc = cli.build_service()
    svc.recover_acks = Mock(side_effect=AssertionError('must not recover code-host acks'))
    svc.worker = Mock(side_effect=AssertionError('must not start worker'))
    svc.drift_scheduler = Mock(side_effect=AssertionError('must not schedule drift'))
    names = []
    class Thread:
        def __init__(self, *, name, **kw): names.append(name)
        def start(self): pass
    class Server:
        def __init__(self, *args): pass
        def serve_forever(self): pass
        def server_close(self): pass
    monkeypatch.setattr(service.threading, 'Thread', Thread)
    monkeypatch.setattr(service, 'BoundedHTTPServer', Server)
    service.serve(svc, '127.0.0.1', 0)
    assert names == ['ferry-leases']
    svc.recover_acks.assert_not_called()
    svc.worker.assert_not_called()
    svc.drift_scheduler.assert_not_called()
