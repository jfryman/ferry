"""Contract negotiation is before any local execution or identity work."""
from contextlib import closing
from io import BytesIO
import json
from types import SimpleNamespace
import urllib.error

import pytest
from ferry import api, cli, operator


def transport(monkeypatch, info=None, error=None):
    calls = []
    class Opener:
        def open(self, request, **kwargs):
            calls.append(request)
            if error:
                raise error
            return closing(BytesIO(json.dumps(info).encode()))
    monkeypatch.setattr(api.urllib.request, 'build_opener', lambda *a: Opener())
    return calls


@pytest.mark.parametrize('version,features', [(2, ['example.feature']), (3, ['example.feature', 'future.feature'])])
def test_feature_not_api_equality_and_invocation_cache(monkeypatch, version, features):
    calls = transport(monkeypatch, dict(api=version, version='0.6.0', features=[*features, 'run.known_hosts']))
    monkeypatch.setitem(api.REQUIREMENTS, ('run', 'example'), ('example.feature', 'upgrade the service or drop --example'))
    args = SimpleNamespace(service='https://ferry.example.com', example='yes')
    contract = api.check_requirements('run', args)
    contract.require('example.feature', 'upgrade')
    assert len(calls) == 1
    api.check_requirements('run', args)
    assert len(calls) == 2


def test_old_service_refuses_before_git_credentials_or_ansible(monkeypatch):
    transport(monkeypatch, error=urllib.error.HTTPError('https://ferry.example.com', 404, '', {}, None))
    monkeypatch.setitem(api.REQUIREMENTS, ('run', 'tags'), ('run.tags', 'upgrade the service or drop --tags'))
    def forbidden(*a, **kw):
        pytest.fail('git, credential, or ansible work started')
    monkeypatch.setattr(operator, 'verified_sha', forbidden)
    monkeypatch.setattr(operator.subprocess, 'run', forbidden)
    monkeypatch.setattr(operator.subprocess, 'Popen', forbidden)
    args = SimpleNamespace(repo='.', service='https://ferry.example.com', insecure_http=False, tags='x')
    with pytest.raises(operator.OperatorError, match=r'service ferry unknown \(API 1\) lacks run.tags; upgrade the service or drop --tags'):
        operator.run(args)


@pytest.mark.parametrize('info', [None, {}, {'api': True}, {'api': 2, 'version': 'bad\nversion', 'features': []}])
def test_invalid_contract_fails_closed(monkeypatch, info):
    transport(monkeypatch, info)
    with pytest.raises(api.ContractError):
        api.ServiceContract('https://ferry.example.com').require('x', 'upgrade')


def test_version_output(monkeypatch, capsys):
    transport(monkeypatch, dict(api=3, version='0.6.0', features=['example.feature']))
    assert cli.main(['version']) == 0
    output = capsys.readouterr().out
    from ferry import __version__
    assert f'CLI ferry {__version__} (API {api.API})' in output
    assert 'service ferry 0.6.0 (API 3); features: example.feature' in output
    transport(monkeypatch, error=OSError())
    cli.main(['version'])
    assert 'service unreachable' in capsys.readouterr().out


def test_tags_cli_requires_feature_before_execution(monkeypatch, capsys):
    transport(monkeypatch, dict(api=2, version='0.5.0', features=[]))
    def forbidden(*a, **kwargs):
        pytest.fail('execution started without run.tags')
    monkeypatch.setattr(operator, 'verified_sha', forbidden)
    monkeypatch.setattr(operator.subprocess, 'run', forbidden)
    monkeypatch.setattr(operator.subprocess, 'Popen', forbidden)
    assert cli.main(['run', 'site.yml', '--tags', 'x']) == 1
    assert 'service ferry 0.5.0 (API 2) lacks run.tags; upgrade the service or drop --tags' in capsys.readouterr().err


def test_tags_advertised():
    assert 'run.tags' in api.advertised(SimpleNamespace(settings=SimpleNamespace(mode='webhook')))['features']
    assert 'run.tag_guardrail' not in api.advertised(SimpleNamespace(settings=SimpleNamespace(mode='webhook')))['features']


@pytest.mark.parametrize('version', ['0.6.0', '0.6.0rc1', '0.6.0.dev3', '0.6.0+local.1', '1!2.0.0'])
def test_pep440_service_versions_are_accepted(monkeypatch, version):
    transport(monkeypatch, dict(api=2, version=version, features=['run.tags']))
    api.ServiceContract('https://ferry.example.com').require('run.tags', 'upgrade')


@pytest.mark.parametrize('version', ['', 'v0.6.0', '0.6 0', 'x' * 65, '0.6.0\n'])
def test_unprintable_or_oversized_service_versions_fail_closed(monkeypatch, version):
    transport(monkeypatch, dict(api=2, version=version, features=['run.tags']))
    with pytest.raises(api.ContractError):
        api.ServiceContract('https://ferry.example.com').require('run.tags', 'upgrade')


def test_skip_tags_requires_feature_before_execution(monkeypatch, capsys):
    import ferry.operator as operator
    transport(monkeypatch, dict(api=2, version='0.7.0', features=['run.tags']))
    monkeypatch.setattr(operator, 'verified_sha', lambda *a: pytest.fail('execution started'))
    assert cli.main(['run', 'site.yml', '--skip-tags', 'omitted']) == 1
    assert 'lacks run.skip_tags; upgrade the service or drop --skip-tags' in capsys.readouterr().err


def test_skip_tags_advertised_both_modes():
    for mode in ('webhook', 'run-only'):
        assert 'run.skip_tags' in api.advertised(SimpleNamespace(settings=SimpleNamespace(mode=mode)))['features']


def test_limit_requires_checked_feature_before_git(monkeypatch):
    from types import SimpleNamespace
    import ferry.operator as operator
    transport(monkeypatch, dict(api=2, version='0.7.0', features=['run.tags']))
    monkeypatch.setattr(operator, 'verified_sha', lambda *a: pytest.fail('git reached'))
    with pytest.raises(operator.OperatorError, match='lacks run.limit_checked'):
        operator.run(SimpleNamespace(repo='.', service='https://ferry.example.com',
                                    insecure_http=False, limit='web-1'))


def test_base_run_requires_trusted_host_key_response_before_git(monkeypatch):
    transport(monkeypatch, dict(api=4, version='0.8.0', features=['run.tags', 'run.skip_tags', 'run.limit_checked']))
    monkeypatch.setattr(operator, 'verified_sha', lambda *a: pytest.fail('git reached'))
    with pytest.raises(operator.OperatorError, match='lacks run.known_hosts'):
        operator.run(SimpleNamespace(repo='.', service='https://ferry.example.com', insecure_http=False))
