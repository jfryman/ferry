"""Explicit run-only startup, trusted config source and absent webhook route."""
import http.client
import threading
from http.server import ThreadingHTTPServer
from unittest.mock import Mock

import pytest
from ferry import cli
from ferry.service import make_handler
from ferry.workspace import Workspace

REAL_WORKSPACE_MAIN = Workspace.main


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
    with pytest.raises(SystemExit, match='FERRY_RUN_REPO_TOKEN_FILE'):
        cli.build_service()


def test_unavailable_trusted_config_fails_startup(run_only_env):
    run_only_env[2].side_effect = RuntimeError('unavailable')
    with pytest.raises(RuntimeError):
        cli.build_service()


def test_missing_ferry_yaml_fails_startup(run_only_env):
    (run_only_env[1]/'ferry.yaml').unlink()
    with pytest.raises(SystemExit, match="requires default-branch ferry.yaml"):
        cli.build_service()


def test_drift_is_not_a_run_only_feature(run_only_env, monkeypatch):
    monkeypatch.setenv('FERRY_DRIFT_INTERVAL_HOURS', '1')
    with pytest.raises(SystemExit, match='drift is unavailable'):
        cli.build_service()


def test_webhook_not_mounted_and_api_still_authenticates(run_only_env):
    svc = cli.build_service()
    assert svc.standby
    assert svc.state.claim()
    svc.open_stores()
    svc.standby = False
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
        svc.state.release_claim()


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
        def join(self): pass
    class Server:
        def __init__(self, *args): pass
        def serve_forever(self): pass
        def server_close(self): pass
        def stop(self): pass
        def finish_requests(self, seconds): pass
    monkeypatch.setattr(service.threading, 'Thread', Thread)
    monkeypatch.setattr(service, 'BoundedHTTPServer', Server)
    service.serve(svc, '127.0.0.1', 0)
    assert names == ['ferry-leases']
    svc.recover_acks.assert_not_called()
    svc.worker.assert_not_called()
    svc.drift_scheduler.assert_not_called()


def test_run_only_configures_info_audit_logging(run_only_env):
    import logging
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    root.handlers = []
    root.setLevel(logging.WARNING)
    try:
        cli.build_service()
        assert root.handlers
        assert logging.getLogger('ferry.runs').isEnabledFor(logging.INFO)
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers = handlers
        root.setLevel(level)


@pytest.mark.parametrize('setting', [
    'FERRY_WEBHOOK_SECRET', 'FERRY_WEBHOOK_SECRET_FILE', 'FERRY_GITHUB_APP_ID',
    'FERRY_GITHUB_APP_KEY_FILE', 'FERRY_GITHUB_REPO', 'FERRY_GITHUB_INSTALLATION_ID',
    'FERRY_GITHUB_GIT_URL', 'FERRY_GITLAB_URL', 'FERRY_GITLAB_TOKEN',
    'FERRY_GITLAB_TOKEN_FILE', 'FERRY_GITLAB_PROJECT', 'FERRY_GITLAB_GIT_URL',
    'FERRY_EXECUTOR_SOCKET', 'FERRY_VCS', '--vcs'])
def test_run_only_refuses_conflicting_webhook_settings(run_only_env, monkeypatch, setting):
    if setting != '--vcs':
        monkeypatch.setenv(setting, 'example-setting')
    with pytest.raises(SystemExit, match='run-only refuses webhook settings: ' + setting):
        cli.build_service('github' if setting == '--vcs' else None)


@pytest.mark.parametrize('error,retry', [
    ('Could not resolve host: example.com', True),
    ('Failed to connect to example.com', True),
    ('The requested URL returned error: 503', True),
    ('Authentication failed', False),
    ('The requested URL returned error: 401', False),
    ('The requested URL returned error: 404', False),
    ('repository not found', False),
    ('invalid reference', False),
])
def test_run_only_startup_retries_transport_not_auth(run_only_env, error, retry):
    from ferry.workspace import CheckoutError
    main = run_only_env[2]
    result = main.return_value
    main.side_effect = [CheckoutError(error), result]
    sleeps = []
    if retry:
        assert cli.build_service_with_retry(attempts=2, sleep=sleeps.append).settings.mode == 'run-only'
        assert sleeps == [1.0] and main.call_count == 2
    else:
        with pytest.raises(CheckoutError):
            cli.build_service_with_retry(attempts=2, sleep=sleeps.append)
        assert not sleeps and main.call_count == 1


def test_real_main_fetch_uses_token_header_not_url_or_argv(tmp_path, monkeypatch):
    import base64
    import subprocess
    from ferry import workspace
    # Use the environment fixture's setup without its mocked main implementation.
    fixture = run_only_env.__wrapped__(tmp_path, monkeypatch)
    monkeypatch.setattr(Workspace, 'main', REAL_WORKSPACE_MAIN)
    trusted = fixture[1]
    def git(*args):
        return subprocess.run(['git', *args], cwd=trusted, check=True, capture_output=True, text=True).stdout.strip()
    git('init', '-b', 'main')
    git('config', 'user.email', 'operator@example.com')
    git('config', 'user.name', 'Operator')
    git('add', '.')
    git('commit', '-m', 'trusted config')
    sha = git('rev-parse', 'HEAD')
    original_run = subprocess.run
    fetches = []
    def transport(argv, **kw):
        if argv[:2] == ['git', 'fetch']:
            fetches.append((list(argv), dict(kw['env'])))
            assert argv[-2] == 'https://github.com/example/playbooks.git'
            assert all('example-read-token' not in value for value in argv)
            # Substitute only the transport destination; real fetch_commit/main still run git.
            argv = [*argv[:-2], str(trusted), argv[-1]]
        return original_run(argv, **kw)
    monkeypatch.setattr(workspace.subprocess, 'run', transport)
    spy = Mock(wraps=workspace.fetch_commit)
    monkeypatch.setattr(workspace, 'fetch_commit', spy)
    svc = cli.build_service()
    assert svc.settings.mode == 'run-only'
    spy.assert_called_once()
    assert spy.call_args.args[4] == 'example-read-token'
    assert fetches
    argv, env = fetches[0]
    assert env['GIT_CONFIG_KEY_0'] == 'http.extraHeader'
    expected = base64.b64encode(b'x-access-token:example-read-token').decode()
    assert env['GIT_CONFIG_VALUE_0'] == 'Authorization: Basic ' + expected
    assert all(expected not in value for value in argv)
    assert git('rev-parse', 'HEAD') == sha
    config = (svc.workspace.root/'main/.git/config').read_text()
    assert 'example-read-token' not in config and expected not in config
