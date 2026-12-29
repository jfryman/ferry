#!/usr/bin/env python3
"""Prove live S3 credential rotation against Ceph 20.2.4 and OpenBao 2.7.2.

Why: mocked secret sources cannot prove a running owner reloads real OpenBao keys.
Who: developers with Docker, cryptography, Ansible and the service test environment.
Usage: PYTHONPATH=src python deploy/local/s3/serve-credentials-lab.py
Changes: creates and removes two uniquely named local disposable containers,
private temporary files and one service child; never uses production credentials.
Git, Ansible, JWT authentication, OpenBao KV, HTTP and S3 are real. The code host
is the existing synthetic test_service fixture. No credential values are printed.
"""
import argparse
import base64
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

SPEC = importlib.util.spec_from_file_location('serve_process_lab', Path(__file__).with_name('serve-process-lab.py'))
BASE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BASE)
from ferry.s3serve import Persistence, configured
from ferry.s3state import _decode
from ferry.s3store import S3Store


def docker(*arguments, environment=None):
    result = subprocess.run(['docker', *arguments], capture_output=True, text=True, timeout=120,
                            env=environment)
    if result.returncode:
        # Container commands may include fixture keys: never echo argv or stderr.
        raise RuntimeError('owned fixture Docker command failed')
    return result.stdout.strip()


def bao_call(endpoint, token, path, data=None, method=None):
    body = json.dumps(data).encode() if data is not None else None
    request = urllib.request.Request(endpoint + '/v1/' + path, body,
        {'X-Vault-Token': token, 'Content-Type': 'application/json'}, method=method)
    with urllib.request.urlopen(request, timeout=5) as response:
        raw = response.read()
        return json.loads(raw) if raw else None


def workload_identity(root, endpoint, token):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = key.public_key().public_bytes(serialization.Encoding.PEM,
                                           serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    bao_call(endpoint, token, 'sys/auth/jwt', {'type': 'jwt'})
    bao_call(endpoint, token, 'auth/jwt/config', {'jwt_validation_pubkeys': [public], 'bound_issuer': 'ferry-lab'})
    bao_call(endpoint, token, 'sys/policies/acl/ferry', {'policy':
        'path "secret/data/s3" { capabilities = ["read"] }'})
    bao_call(endpoint, token, 'auth/jwt/role/ferry', {'role_type': 'jwt', 'bound_audiences': ['ferry'],
        'user_claim': 'sub', 'bound_subject': 'rotation-lab', 'token_policies': ['ferry'], 'token_ttl': '5m'})
    def encoded(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b'=')
    payload = encoded({'alg': 'RS256', 'typ': 'JWT'}) + b'.' + encoded({
        'iss': 'ferry-lab', 'sub': 'rotation-lab', 'aud': 'ferry',
        'iat': int(time.time()), 'exp': int(time.time()) + 900})
    signature = key.sign(payload, padding.PKCS1v15(), hashes.SHA256())
    jwt = root / 'workload.jwt'
    jwt.write_bytes(payload + b'.' + base64.urlsafe_b64encode(signature).rstrip(b'='))
    jwt.chmod(0o600)
    return jwt


def worker(arguments):
    from ferry.cli import _env, _service_secret
    root = Path(arguments.directory)
    def persistence(unused_remote):
        remote = configured(_env, _service_secret)
        # Observe real failures without changing request, retry or refresh behavior.
        for transport in (remote.store.store, remote.run_store.store):
            original = transport._request
            def observed(*args, _original=original, **kwargs):
                response = _original(*args, **kwargs)
                if response[0] in (401, 403):
                    (root / 'auth-denied').touch()
                return response
            transport._request = observed
        return Persistence(remote)
    BASE.Persistence = persistence
    BASE.worker(arguments)


class Child(BASE.Child):
    def __init__(self, root, endpoint, bucket, environment):
        root.mkdir()
        self.root = root
        self.port = BASE.port()
        self.log = (root / 'service.log').open('w')
        self.process = subprocess.Popen([sys.executable, __file__, '--worker', '--directory', str(root),
            '--endpoint', endpoint, '--bucket', bucket, '--port', str(self.port)],
            env=environment, stdout=self.log, stderr=subprocess.STDOUT)

    def text(self, path):
        with urllib.request.urlopen(f'http://127.0.0.1:{self.port}{path}', timeout=5) as response:
            return response.read().decode()


def read_jobs(store):
    envelope, raw = _decode(store.get('state').body)
    with sqlite3.connect(':memory:') as database:
        database.deserialize(raw)
        jobs = database.execute('SELECT result FROM jobs ORDER BY id').fetchall()
    return envelope, jobs


def lab():
    root_parent = Path('/private/tmp/fs3final')
    root_parent.mkdir(parents=True, exist_ok=True)
    names = ['ferry-key-lab-ceph-' + uuid.uuid4().hex[:10],
             'ferry-key-lab-bao-' + uuid.uuid4().hex[:10]]
    child = None
    with tempfile.TemporaryDirectory(prefix='key-lab-', dir=root_parent) as directory:
        root = Path(directory)
        token = uuid.uuid4().hex
        sensitive = ('testkey', 'testsecret', token)
        try:
            docker('run', '--detach', '--name', names[0], '--publish', '127.0.0.1::8000',
                '--entrypoint', 'bash', '--volume', str(BASE.ROOT / 'deploy/local/s3/start-ceph.sh') +
                ':/start-ceph.sh:ro', 'quay.io/ceph/ceph:v20.2.4', '/start-ceph.sh')
            docker('run', '--detach', '--name', names[1], '--publish', '127.0.0.1::8200',
                '--env', 'BAO_DEV_ROOT_TOKEN_ID', 'openbao/openbao:2.7.2',
                'server', '-dev', '-dev-listen-address=0.0.0.0:8200',
                environment={**os.environ, 'BAO_DEV_ROOT_TOKEN_ID': token})
            endpoint = 'http://' + docker('port', names[0], '8000/tcp')
            bao_endpoint = 'http://' + docker('port', names[1], '8200/tcp')
            BASE.wait_for('OpenBao dev readiness', lambda: bao_call(bao_endpoint, token, 'sys/health'))
            jwt = workload_identity(root, bao_endpoint, token)
            bao_call(bao_endpoint, token, 'secret/data/s3', {'data': {'access': 'testkey', 'secret': 'testsecret'}})
            bucket = 'keys-' + uuid.uuid4().hex
            initial = BASE.remote(endpoint, bucket)
            BASE.wait_for('Ceph gateway and bucket', lambda: initial.store._request('PUT', '')[0] == 200)
            Persistence(initial).initialize()
            # Exclude ambient Ferry configuration, particularly any production secret sources.
            environment = {name: value for name, value in os.environ.items() if not name.startswith('FERRY_')}
            environment.update(FERRY_S3_ENDPOINT=endpoint, FERRY_S3_STATE_BUCKET=bucket,
                FERRY_JOB_TIMEOUT_MINUTES='5', FERRY_OPENBAO_ADDR=bao_endpoint,
                FERRY_OPENBAO_JWT_FILE=str(jwt), FERRY_OPENBAO_AUTH_MOUNT='jwt', FERRY_OPENBAO_AUTH_ROLE='ferry',
                FERRY_S3_ACCESS_KEY_ID_OPENBAO='secret/data/s3#access',
                FERRY_S3_SECRET_KEY_OPENBAO='secret/data/s3#secret')
            child = Child(root / 'owner', endpoint, bucket, environment)
            BASE.wait_for('owner using real OpenBao sources', child.active)
            child.plan(1)
            first_envelope, first_jobs = read_jobs(initial.store)
            assert first_jobs == [('ok',)]
            original_pid = child.process.pid
            print('PASS: real JWT/OpenBao startup sources; first confirmed Ansible plan', flush=True)
            user = json.loads(docker('exec', names[0], 'radosgw-admin', 'key', 'create',
                                    '--uid=test', '--key-type=s3', '--gen-access-key', '--gen-secret'))
            replacement = next(key for key in user['keys'] if key['access_key'] != 'testkey')
            new_access, new_secret = replacement['access_key'], replacement['secret_key']
            sensitive += (new_access, new_secret)
            bao_call(bao_endpoint, token, 'secret/data/s3', {'data': {'access': new_access, 'secret': new_secret}})
            docker('exec', names[0], 'radosgw-admin', 'key', 'rm', '--uid=test',
                   '--key-type=s3', '--access-key=testkey')
            # A non-refreshing client independently proves the old gateway key is invalid.
            BASE.wait_for('old key invalidated at gateway', lambda: initial.store._request('GET', 'state')[0] == 403)
            BASE.wait_for('running owner observed real authentication rejection',
                          lambda: (child.root / 'auth-denied').exists(), seconds=30)
            BASE.wait_for('same owner recovers readiness', child.active, seconds=90)
            # A second command on the same owner needs a new code-host comment identity.
            from test_service import sign
            request_path = child.root / 'request.json'
            request = json.loads(request_path.read_text())
            payload = json.loads(request['body'])
            payload['comment']['id'] += 1
            body = json.dumps(payload).encode()
            request_path.write_text(json.dumps({'body': body.decode(), 'signature': sign(body)}))
            child.plan(2)
            assert child.process.pid == original_pid and child.process.poll() is None
            fresh = S3Store(endpoint, bucket, lambda: (new_access, new_secret, None))
            envelope, jobs = read_jobs(fresh)
            assert jobs == [('ok',), ('ok',)]
            assert envelope['writer'] == first_envelope['writer']
            assert envelope['epoch'] == first_envelope['epoch']
            assert envelope['counter'] > first_envelope['counter']
            print('PASS: both keys rotated; old gateway key rejected; same PID/writer/epoch confirmed second plan', flush=True)
            visible = child.text('/jobs') + child.text('/metrics') + child.text('/healthz')
            child.process.terminate()
            assert child.process.wait(timeout=25) == 0
            child.log.flush()
            visible += (child.root / 'service.log').read_text()
            visible += (child.root / 'comments.json').read_text()
            assert not any(value in visible for value in (*sensitive, jwt.read_text()))
            print('PASS: jobs, metrics, health, service logs/errors and fixture comments contain no fixture credentials', flush=True)
        except BaseException:
            if child is not None:
                child.log.flush()
                diagnostic = (child.root / 'service.log').read_text()
                comments = child.root / 'comments.json'
                if comments.exists():
                    diagnostic += comments.read_text()
                for value in sensitive:
                    diagnostic = diagnostic.replace(value, '[redacted fixture credential]')
                print(diagnostic[-12000:], file=sys.stderr)
            raise
        finally:
            if child is not None:
                child.stop()
            docker('rm', '--force', *names)
    print('PASS: owned containers, child process and private fixture files removed', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('--directory')
    parser.add_argument('--endpoint')
    parser.add_argument('--bucket')
    parser.add_argument('--port', type=int)
    arguments = parser.parse_args()
    arguments.apply_lab = False
    worker(arguments) if arguments.worker else lab()
