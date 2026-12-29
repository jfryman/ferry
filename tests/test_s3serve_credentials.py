"""S3-only credential reloads are bounded and do not replace pending saves."""
import threading
import time

import pytest

from ferry.s3serve import S3Credentials, RefreshingS3Store, configured
from ferry.s3store import AccessDenied, Written
from test_s3store import server
from test_s3state import Clock
from test_stop import until


def sources():
    values = {'FERRY_S3_ACCESS_KEY_ID': 'fixture-old-access', 'FERRY_S3_SECRET_KEY': 'fixture-old-secret'}
    calls = []
    def secret(file_name, env_name, bao_name):
        calls.append(env_name)
        return lambda: values[env_name]
    return values, calls, secret


@pytest.mark.parametrize('status,code', [(403, 'AccessDenied'), (403, 'InvalidAccessKeyId'),
    (403, 'SignatureDoesNotMatch'), (400, 'ExpiredToken')])
def test_auth_failure_reloads_only_s3_keys_and_retries_exact_save(status, code, caplog):
    values, calls, secret = sources()
    credentials = S3Credentials(secret)
    with server() as (_, state, httpd):
        client = RefreshingS3Store(f'http://127.0.0.1:{httpd.server_port}', 'test', credentials)
        client._quoted = False
        values.update(FERRY_S3_ACCESS_KEY_ID='fixture-new-access', FERRY_S3_SECRET_KEY='fixture-new-secret')
        state['modes'] = [(status, f'<Error><Code>{code}</Code></Error>'.encode())]
        with pytest.raises(AccessDenied) as denied:
            client.create('pending', b'exact pending body')
        assert until(lambda: credentials()[0] == 'fixture-new-access', seconds=2)
        assert isinstance(client.retry(denied.value.save), Written)
        assert state['put_requests'][-1] == state['put_requests'][-2]
        assert len(calls) == 4 and set(calls) == {'FERRY_S3_ACCESS_KEY_ID', 'FERRY_S3_SECRET_KEY'}
        assert 'fixture-old-access' in {key.lower(): value for key, value in state['auth'][0].items()}['authorization']
        assert 'fixture-new-access' in {key.lower(): value for key, value in state['auth'][-1].items()}['authorization']
    assert not any(value in caplog.text for value in ('fixture-old-access', 'fixture-old-secret',
                                                    'fixture-new-access', 'fixture-new-secret'))


def test_reload_never_blocks_other_requests_and_publishes_the_pair_atomically():
    values, calls, secret = sources()
    credentials = S3Credentials(secret)
    entered, release = threading.Event(), threading.Event()
    original = credentials.secret
    def slow(*args):
        loader = original(*args)
        if args[1] == 'FERRY_S3_SECRET_KEY':
            entered.set()
            assert release.wait(3)
        return loader
    credentials.secret = slow
    values.update(FERRY_S3_ACCESS_KEY_ID='fixture-new-access', FERRY_S3_SECRET_KEY='fixture-new-secret')
    try:
        started = time.monotonic()
        credentials.denied()
        assert time.monotonic() - started < .5
        assert entered.wait(2)
        assert credentials() == ('fixture-old-access', 'fixture-old-secret', None)
        started = time.monotonic()
        credentials.denied()
        assert credentials()[0] == 'fixture-old-access'
        assert time.monotonic() - started < .5
    finally:
        release.set()
    assert until(lambda: not credentials.refreshing, seconds=2)
    assert credentials() == ('fixture-new-access', 'fixture-new-secret', None)
    assert len(calls) == 4


def test_failed_and_concurrent_reloads_share_one_minute_cooldown(caplog):
    values, calls, secret = sources()
    clock = Clock()
    credentials = S3Credentials(secret, clock=clock)
    attempts = []
    def fail(*args):
        attempts.append(args[1])
        raise RuntimeError('fixture-secret-must-not-appear')
    credentials.secret = fail
    credentials.denied()
    assert until(lambda: not credentials.refreshing, seconds=2)
    threads = [threading.Thread(target=credentials.denied) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    clock.now = 59
    credentials.denied()
    assert len(attempts) == 1
    credentials.secret = secret
    clock.now = 60
    credentials.denied()
    assert until(lambda: not credentials.refreshing, seconds=2)
    assert len(calls) == 4
    assert 'fixture-secret-must-not-appear' not in caplog.text
    assert 'S3 key refresh failed' in caplog.text


def test_state_and_audit_share_the_same_refresh_budget():
    values, calls, secret = sources()
    env = {'FERRY_S3_ENDPOINT': 'http://fixture.invalid', 'FERRY_S3_STATE_BUCKET': 'state',
           'FERRY_S3_AUDIT_BUCKET': 'audit', 'FERRY_JOB_TIMEOUT_MINUTES': '5'}
    remote = configured(env.get, secret)
    assert remote.store.store.credentials is remote.run_store.store.credentials
    assert len(calls) == 2


def test_refresh_thread_start_failure_keeps_cached_pair_and_cooldown(monkeypatch):
    values, calls, secret = sources()
    clock = Clock()
    credentials = S3Credentials(secret, clock=clock)
    def unavailable(thread):
        raise RuntimeError('fixture-secret-must-not-appear')
    monkeypatch.setattr(threading.Thread, 'start', unavailable)
    credentials.denied()
    assert not credentials.refreshing
    assert credentials() == ('fixture-old-access', 'fixture-old-secret', None)
    assert credentials.last_attempt == 0
    credentials.denied()
    assert len(calls) == 2


@pytest.mark.parametrize('old,new', [
    ('FERRY_S3_ACCESS_KEY', 'FERRY_S3_ACCESS_KEY_ID'),
    ('FERRY_S3_ACCESS_KEY_OPENBAO', 'FERRY_S3_ACCESS_KEY_ID_OPENBAO')])
def test_old_access_key_setting_is_rejected_without_alias(old, new):
    with pytest.raises(ValueError, match=f'{old} is not supported; use {new}'):
        configured({old: 'unused-old-value'}.get, lambda *args: None)


def test_access_key_id_is_not_environment_masked_but_secret_still_is():
    from ferry.sanitize import Redactor, MASK
    redactor = Redactor(environ={
        'FERRY_S3_ACCESS_KEY_ID': 'fixture-access-identifier',
        'FERRY_S3_SECRET_KEY': 'fixture-private-secret'})
    link = 'https://fixture.invalid/fixture-access-identifier/report'
    assert redactor.text(link) == link
    assert redactor.text('fixture-private-secret') == MASK
