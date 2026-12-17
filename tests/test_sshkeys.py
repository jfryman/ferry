"""SSH key types (ferry.sshkeys): every registered type is exercised with real ssh-keygen keys and
certificates, and the configured type flows through the service, the run API and `ferry run`."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from ferry import api, sshkeys
from ferry.credentials import OpenBao, OpenBaoSettings, job_credentials
from ferry.runs import certificate_details

ALL_TYPES = list(sshkeys.KEY_TYPES.values())


def make_key(tmp_path, key_type, name='key'):
    """A real key of this type, made the way ferry makes it. Returns the private key path."""
    path = tmp_path / name
    subprocess.run(sshkeys.keygen_command(key_type, str(path)), check=True, capture_output=True)
    return path


def sign(tmp_path, key_type, key_path, serial=77, host=False):
    """A real certificate for key_path, signed by a CA of the same type. Returns its text."""
    ca = make_key(tmp_path, key_type, 'ca')
    command = ['ssh-keygen', '-q', '-s', str(ca), '-I', 'test', '-n', 'ferry', '-V', '+30m', '-z', str(serial)]
    if host:
        command.append('-h')
    subprocess.run([*command, f'{key_path}.pub'], check=True, capture_output=True)
    return (tmp_path / f'{key_path.name}-cert.pub').read_text()


@pytest.mark.parametrize('key_type', ALL_TYPES, ids=lambda t: t.name)
def test_every_registered_type_round_trips_through_real_openssh(tmp_path, key_type):
    key = make_key(tmp_path, key_type)
    assert key.name == key_type.file_name or key.name == 'key'
    public = (tmp_path / 'key.pub').read_text()
    assert public.startswith(key_type.algorithm + ' ')
    assert sshkeys.read_public_key(public, (key_type,)) is key_type
    details = sshkeys.read_certificate(sign(tmp_path, key_type, key), (key_type,))
    assert (details.key_type, details.serial, details.kind) == (key_type, 77, 1)


def test_default_is_ed25519_only_which_is_the_behaviour_before_the_setting():
    assert sshkeys.parse_key_types(None) == (sshkeys.KEY_TYPES['ed25519'],)
    assert sshkeys.parse_key_types('') == (sshkeys.KEY_TYPES['ed25519'],)
    assert OpenBaoSettings(addr='x', jwt_file='y').ssh_key_types == (sshkeys.KEY_TYPES['ed25519'],)


def test_configuration_is_a_preferred_first_list_without_duplicates():
    chosen = sshkeys.parse_key_types(' ecdsa-p384 , ed25519,ecdsa-p384 ')
    assert [t.name for t in chosen] == ['ecdsa-p384', 'ed25519']


def test_unknown_type_in_configuration_is_refused_by_name():
    with pytest.raises(ValueError, match="unknown SSH key type 'mldsa'"):
        sshkeys.parse_key_types('ecdsa-p384,mldsa')


@pytest.mark.parametrize('offered', ['ed25519', 'ecdsa-p256', 'ecdsa-p521'])
def test_a_real_key_of_another_type_is_refused_and_named(tmp_path, offered):
    public = (make_key(tmp_path, sshkeys.KEY_TYPES[offered]).with_suffix('.pub')).read_text()
    accepted = sshkeys.parse_key_types('ecdsa-p384')
    with pytest.raises(ValueError, match=f'{offered} is not accepted here; accepted: ecdsa-p384'):
        sshkeys.read_public_key(public, accepted)


@pytest.mark.parametrize('line', [
    'ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAAAgQC example',  # not registered
    'ecdsa-sha2-nistp384 not-base64!',
    'ecdsa-sha2-nistp384',
    '',
])
def test_malformed_or_unregistered_public_keys_are_refused(line):
    with pytest.raises(ValueError):
        sshkeys.read_public_key(line, tuple(ALL_TYPES))


def test_wire_contents_must_match_the_claimed_type(tmp_path):
    """A P-256 key relabelled as P-384 is refused: the curve field inside the key is checked too."""
    p256 = make_key(tmp_path, sshkeys.KEY_TYPES['ecdsa-p256']).with_suffix('.pub').read_text()
    relabelled = 'ecdsa-sha2-nistp384 ' + p256.split()[1]
    with pytest.raises(ValueError):
        sshkeys.read_public_key(relabelled, sshkeys.parse_key_types('ecdsa-p384'))


def test_certificate_of_a_type_not_accepted_is_refused(tmp_path):
    ed25519 = sshkeys.KEY_TYPES['ed25519']
    cert = sign(tmp_path, ed25519, make_key(tmp_path, ed25519))
    with pytest.raises(ValueError, match='not one of the accepted'):
        certificate_details(cert, sshkeys.parse_key_types('ecdsa-p384'))


def test_host_certificates_are_refused(tmp_path):
    p384 = sshkeys.KEY_TYPES['ecdsa-p384']
    cert = sign(tmp_path, p384, make_key(tmp_path, p384), host=True)
    with pytest.raises(ValueError, match='not a user certificate'):
        certificate_details(cert, (p384,))


def test_every_type_s_private_key_files_are_redacted():
    from ferry.config import RedactConfig
    globs = RedactConfig().sensitive_paths
    for key_type in ALL_TYPES:
        assert f'*/{key_type.file_name}*' in globs


@pytest.mark.parametrize('configured', ['ed25519', 'ecdsa-p384'])
def test_service_jobs_generate_the_first_configured_type(tmp_path, configured):
    key_type = sshkeys.KEY_TYPES[configured]
    signed = []

    def transport(method, url, headers, body):
        path = url.split('/v1/', 1)[1]
        if path.endswith('/login'):
            return 200, b'{"auth": {"client_token": "s.job"}}'
        if '/sign/' in path:
            public = json.loads(body)['public_key']
            signed.append(sshkeys.read_public_key(public, (key_type,)))
            return 200, json.dumps({'data': {'signed_key': key_type.certificate_algorithm + ' AAAA'}}).encode()
        return 204, b''

    jwt = tmp_path / 'jwt'
    jwt.write_text('token')
    settings = OpenBaoSettings(addr='https://bao', jwt_file=str(jwt),
                               ssh_key_types=sshkeys.parse_key_types(f'{configured},ed25519'))
    with job_credentials(OpenBao(settings, transport)) as env:
        assert env['ANSIBLE_PRIVATE_KEY_FILE'].endswith('/' + key_type.file_name)
    assert signed == [key_type]


def test_service_advertises_its_types_preferred_first():
    service = SimpleNamespace(settings=SimpleNamespace(mode='webhook'),
                              bao=SimpleNamespace(s=SimpleNamespace(
                                  ssh_key_types=sshkeys.parse_key_types('ecdsa-p384,ed25519'))))
    info = api.advertised(service)
    assert 'run.ssh_key_types' in info['features']
    assert info['ssh_key_types'] == ['ecdsa-p384', 'ed25519']


def test_service_without_openbao_advertises_no_types():
    info = api.advertised(SimpleNamespace(settings=SimpleNamespace(mode='webhook'), bao=None))
    assert 'run.ssh_key_types' not in info['features'] and 'ssh_key_types' not in info


@pytest.mark.parametrize('info,expected', [
    (dict(features=[]), 'ed25519'),  # an older service: it only ever accepted ed25519
    (dict(features=['run.ssh_key_types'], ssh_key_types=['ecdsa-p384', 'ed25519']), 'ecdsa-p384'),
    # A newer service may list a type this ferry doesn't know yet: take the first one it does.
    (dict(features=['run.ssh_key_types'], ssh_key_types=['future-pq', 'ecdsa-p384']), 'ecdsa-p384'),
])
def test_ferry_run_generates_what_the_service_advertises(info, expected):
    contract = SimpleNamespace(info=info)
    assert api.ssh_key_type(contract).name == expected


def test_ferry_run_stops_when_it_knows_none_of_the_advertised_types():
    contract = SimpleNamespace(info=dict(features=['run.ssh_key_types'], ssh_key_types=['future-pq']))
    with pytest.raises(api.ContractError, match='upgrade ferry'):
        api.ssh_key_type(contract)
