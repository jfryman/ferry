#!/usr/bin/env python3
"""Prove first-slice S3 serve ownership with two real processes and Ceph 20.2.4.

Why: snapshot unit tests do not exercise HTTP admission, service shutdown or actual
Ansible plans across owners. Who: developers with Docker and the test environment.
Usage: PYTHONPATH=src python deploy/local/s3/serve-process-lab.py
Changes: owns one uniquely named disposable Ceph container, synthetic Git repos,
private temporary files and child processes. No production access or real keys.
The code-host API is a fixture; Git, HTTP, Ansible, SQLite and Ceph are real.
"""
import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'tests'))
from ferry.s3serve import Persistence
from ferry.s3state import S3State
from ferry.s3store import S3Store, StoreError


def remote(endpoint, bucket):
    return S3State(S3Store(endpoint, bucket, lambda: ('testkey', 'testsecret', None)))


def worker(args):
    import logging
    logging.basicConfig(level=logging.INFO)
    from test_service import World, sign, R
    from ferry.runner import AnsibleRunner
    from ferry.service import Service, Settings, serve
    root = Path(args.directory)
    repo = root / 'repo'
    repo.mkdir(parents=True)
    (repo / 'ferry.yaml').write_text('inventories:\n  - {name: homelab, path: inventories/homelab}\napply:\n  max_plan_age_hours: 24\n')
    inventory = repo / 'inventories/homelab'
    inventory.mkdir(parents=True)
    (inventory / 'hosts.yml').write_text('all: {hosts: {ntp-1: {ansible_connection: local}}}\n')
    if args.apply_lab:
        import yaml
        tasks = [dict(name='Write fixture target', **{'ansible.builtin.copy':
                     dict(dest=str(root / 'target'), content='fixture\n', mode='0600')}),
                 dict(name='Hold the real apply', **{'ansible.builtin.shell':
                     'touch ' + str(root / 'ansible-running') + '; while ! test -f ' +
                     str(root / 'release') + '; do sleep 0.2; done'},
                     when='not ansible_check_mode', changed_when=False)]
        (repo / 'site.yml').write_text(yaml.safe_dump([dict(hosts='all', gather_facts=False, tasks=tasks)]))
    else:
        (repo / 'site.yml').write_text('- hosts: all\n  gather_facts: false\n  tasks:\n    - ansible.builtin.debug: {msg: s3-service-plan}\n')
    if (root / 'operator-sign-hang').exists():
        import yaml
        config = yaml.safe_load((repo / 'ferry.yaml').read_text())
        config['inventories'][0]['apply'] = {'run_allowed': ['fixture-operator']}
        (repo / 'ferry.yaml').write_text(yaml.safe_dump(config, sort_keys=False))
    world = World(repo, root / 'world')
    if (root / 'continues').exists():
        # A second copy that works on the same pull request: same commit, comments and repository.
        previous = Path((root / 'continues').read_text())
        request = json.loads((previous / 'request.json').read_text())
        world.sha = json.loads(request['body'])['comment']['body'].split('--sha ', 1)[1]
        world.comments = json.loads((previous / 'comments.json').read_text())
        world._comment_ids = max(row['id'] for row in world.comments)
        for row in world.comments:
            world.gh.routes[('PATCH', f"{R}/issues/comments/{row['id']}")] = lambda query, data, row=row: world._edit(row, data)
        from ferry.workspace import Workspace
        world.svc.workspace = Workspace(root / 'continued-work', 'file://' + str(previous / 'world/remote.git'))
    world.reviews.append(dict(state='APPROVED', commit_id=world.sha, user={'login': 'reviewer-example'}))
    world.gh.routes[('GET', f'{R}/pulls')] = lambda query, data: (200,
        [world.pr_event()['pull_request']] if (root / 'open-change').exists() else [])
    world.gh.routes[('GET', f'{R}/collaborators/reviewer-example/permission')] = lambda query, data: (200, {'role_name': 'write'})
    original_post = world._post
    original_edit = world._edit
    def post(query, data):
        answer = original_post(query, data)
        (root / 'comments.json').write_text(json.dumps(world.comments))
        return answer
    def edit(comment, data):
        answer = original_edit(comment, data)
        (root / 'comments.json').write_text(json.dumps(world.comments))
        return answer
    world._edit = edit
    world.gh.routes[('POST', f'{R}/issues/1/comments')] = post
    statuses = []
    def status(query, data):
        statuses.append({**data, 'observed_at': time.monotonic()})
        (root / 'statuses.json').write_text(json.dumps(statuses))
        return 201, data
    world.gh.routes[('POST', f'{R}/statuses/{world.sha}')] = status
    persistence = Persistence(remote(args.endpoint, args.bucket))
    if (root / 'claim-race').exists():
        barrier = Path((root / 'claim-race').read_text())
        original_write = persistence.remote._write
        raced = False
        def racing_write(key, body, etag=None):
            nonlocal raced
            if key == 'lease' and not raced:
                raced = True
                (barrier / str(os.getpid())).touch()
                wait_for('both lease contenders read the released lease',
                         lambda: len(list(barrier.iterdir())) == 2, seconds=15)
            return original_write(key, body, etag)
        persistence.remote._write = racing_write
    def runner(checkout, marker, env):
        actual = AnsibleRunner(checkout, marker, env=env,
                               ansible_playbook=str(Path(sys.executable).parent / 'ansible-playbook'))
        original = actual.run
        def run(request):
            if not request.check:
                (root / 'apply-dispatched').touch()
            result = original(request)
            if not request.check:
                (root / 'ansible-finished').touch()
            return result
        actual.run = run
        return actual
    started = time.monotonic()
    service = Service(settings=Settings(repo='acme/ansible', job_timeout_minutes=5,
                                       galaxy='skip', catchup_interval_minutes=0, commit_status=True),
                      vcs=world.svc.vcs, workspace=world.svc.workspace, secret=b'whsec',
                      state=persistence.state, locks=persistence.locks,
                      runner_factory=runner, clock=lambda: world.svc.clock() + time.monotonic() - started)
    if (root / 'operator-open').exists():
        from ferry.runs import Runs
        service.runs = Runs(service, verifier=object())
    if (root / 'operator-sign-hang').exists():
        from types import SimpleNamespace
        from cryptography.hazmat.primitives.asymmetric import ed25519
        from cryptography.hazmat.primitives import serialization
        from ferry import sshkeys
        from ferry.runs import Runs
        service.settings.run_allowed_subjects = ('fixture-operator',)
        service.runs = Runs(service, verifier=SimpleNamespace(verify=lambda token: {'sub': 'fixture-operator'}))
        def sign_hangs(*args, **kwargs):
            (root / 'signing').touch()
            threading.Event().wait()
        service.bao = SimpleNamespace(s=SimpleNamespace(ssh_key_types=sshkeys.parse_key_types(None),
            vault_password_path=None), login=lambda: 'fixture-token', sign_ssh_key=sign_hangs,
            revoke=lambda token: None)
        public = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
        (root / 'operator-request.json').write_text(json.dumps(dict(playbook='site.yml', mode='check',
            inventory='homelab', sha=world.sha, public_key=public)))
        (root / 'private-path').write_text(str(persistence.path.parent))
    if (root / 'hold-release').exists():
        original_save = persistence.remote.save
        def release_save(path):
            if service.stopping.is_set():
                (root / 'releasing').touch()
                threading.Event().wait()
            return original_save(path)
        persistence.remote.save = release_save
    original_open = service.open_stores
    def open_stores():
        original_open()
        if (root / 'operator-open').exists():
            # Seed through the real operator-store interface, without issuing a
            # credential: this proof is about an open lease, not authentication.
            service.runs.save(dict(run_id='fixture-open-operator', state='active',
                mode='apply', inventory='homelab', sha=world.sha, holder='fixture operator',
                subject='fixture', started=service.clock(), lease_expires_at=service.clock() + 600))
            (root / 'operator-opened').touch()
        if (root / 'hold-recovery').exists():
            (root / 'recovering').touch()
            while not persistence.failure and not (root / 'go').exists():
                time.sleep(.05)
            if persistence.failure:
                raise persistence.failure
    service.open_stores = open_stores
    # No push event came before this comment, so it has to name the commit it is about. A comment id of its own
    # per process: the shared state would take the same id for a duplicate.
    original_guard = service._start_guard
    def guard(request, execution=None):
        if not request.check and (root / 'hold-before-start').exists():
            (root / 'before-start').touch()
            while not (root / 'go').exists():
                time.sleep(.05)
        original_guard(request, execution)
    service._start_guard = guard
    payload = json.dumps(world.comment_event(f'/ferry plan --sha {world.sha}', cid=1000 + args.port)).encode()
    (root / 'request.json').write_text(json.dumps({'body': payload.decode(), 'signature': sign(payload)}))
    serve(service, '127.0.0.1', args.port)


def wait_for(description, function, seconds=120):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = function()
            if result:
                return result
        except (OSError, StoreError, ValueError):
            pass
        time.sleep(.25)
    raise AssertionError('timed out: ' + description)


def port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


class Child:
    def __init__(self, root, endpoint, bucket, *, apply_lab=False, hold_before_start=False,
                 hold_recovery=False, operator_open=False, claim_race=None, signing_hang=False, release_hang=False,
                 continues=None):
        root.mkdir()
        if continues is not None:
            (root / 'continues').write_text(str(continues))
        if release_hang:
            (root / 'hold-release').touch()
        if signing_hang:
            (root / 'operator-sign-hang').touch()
        if hold_recovery:
            (root / 'hold-recovery').touch()
        if operator_open:
            (root / 'operator-open').touch()
        if claim_race is not None:
            (root / 'claim-race').write_text(str(claim_race))
        if hold_before_start:
            (root / 'hold-before-start').touch()
        self.root = root
        self.port = port()
        self.log = (root / 'service.log').open('w')
        self.process = subprocess.Popen([sys.executable, __file__, '--worker', '--directory', str(root),
                                         '--endpoint', endpoint, '--bucket', bucket, '--port', str(self.port),
                                         *(['--apply-lab'] if apply_lab else [])],
                                        stdout=self.log, stderr=subprocess.STDOUT)

    def get(self, path):
        with urllib.request.urlopen(f'http://127.0.0.1:{self.port}{path}', timeout=3) as response:
            return json.load(response)

    def active(self):
        with urllib.request.urlopen(f'http://127.0.0.1:{self.port}/readyz', timeout=3) as response:
            return response.status == 200

    def plan(self, expected):
        """Post one plan comment and wait until `expected` plans are finished (earlier owners' plans count)."""
        request = json.loads((self.root / 'request.json').read_text())
        headers = {'X-GitHub-Event': 'issue_comment', 'X-GitHub-Delivery': uuid.uuid4().hex,
                   'X-Hub-Signature-256': request['signature']}
        query = urllib.request.Request(f'http://127.0.0.1:{self.port}/webhook',
                                       request['body'].encode(), headers, method='POST')
        with urllib.request.urlopen(query, timeout=10) as response:
            assert response.status == 202
        def completed():
            jobs = self.get('/jobs')['jobs']
            terminal = [row for row in jobs if row['result'] not in ('queued', 'running')]
            assert all(row['result'] == 'ok' for row in terminal), terminal
            return terminal if len(terminal) == len(jobs) == expected else None
        return wait_for('real Ansible plan completion', completed)

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.log.close()


def lab(ceph_version="v20.2.4"):
    name = 'ferry-s3-serve-' + uuid.uuid4().hex[:10]
    children = []
    with tempfile.TemporaryDirectory(prefix='ferry-s3-serve-proof-') as directory:
        root = Path(directory)
        try:
            subprocess.run(['docker', 'run', '--detach', '--name', name, '--publish', '127.0.0.1::8000',
                            '--entrypoint', 'bash', '--volume',
                            str(ROOT / 'deploy/local/s3/start-ceph.sh') + ':/start-ceph.sh:ro',
                            'quay.io/ceph/ceph:' + ceph_version, '/start-ceph.sh'],
                           check=True, stdout=subprocess.DEVNULL)
            endpoint = 'http://' + subprocess.check_output(['docker', 'port', name, '8000/tcp'], text=True).strip()
            bucket = 'state-' + uuid.uuid4().hex
            state = remote(endpoint, bucket)
            wait_for('Ceph gateway and bucket', lambda: state.store._request('PUT', '')[0] == 200)
            Persistence(state).initialize()
            first = Child(root / 'first', endpoint, bucket)
            children.append(first)
            wait_for('first active service', first.active)
            first.plan(1)
            second = Child(root / 'second', endpoint, bucket)
            children.append(second)
            wait_for('second standby health', lambda: second.get('/healthz')['standby'])
            try:
                second.get('/jobs')
                raise AssertionError('standby served database')
            except urllib.error.HTTPError as error:
                assert error.code == 503
            print('PASS: first owner real plan; second process health up and database requests 503', flush=True)
            first.process.terminate()
            assert first.process.wait(timeout=25) == 0
            wait_for('graceful handover', second.active, seconds=20)
            assert len(second.get('/jobs')['jobs']) == 1
            second.plan(2)
            print('PASS: normal stop saved/released lease; successor retained first plan and ran its own', flush=True)
            third = Child(root / 'third', endpoint, bucket)
            children.append(third)
            wait_for('replacement standby', lambda: third.get('/healthz')['standby'])
            second.process.kill()
            second.process.wait(timeout=5)
            started = time.monotonic()
            wait_for('crash takeover after full lease', third.active, seconds=90)
            elapsed = time.monotonic() - started
            assert elapsed >= 55, elapsed
            assert len(third.get('/jobs')['jobs']) == 2
            third.plan(3)
            print(f'PASS: SIGKILL takeover after {elapsed:.1f}s retained both confirmed plans; third real plan passed', flush=True)
        except BaseException:
            for child in children:
                child.log.flush()
                print((child.root / 'service.log').read_text()[-5000:], file=sys.stderr)
                comments = child.root / 'comments.json'
                if comments.exists():
                    print(comments.read_text()[-5000:], file=sys.stderr)
            raise
        finally:
            for child in children:
                child.stop()
            subprocess.run(['docker', 'rm', '--force', name], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print('PASS: owned service processes and Ceph container removed', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--ceph-version', default='v20.2.4')
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('--apply-lab', action='store_true')
    parser.add_argument('--directory')
    parser.add_argument('--endpoint')
    parser.add_argument('--bucket')
    parser.add_argument('--port', type=int)
    arguments = parser.parse_args()
    worker(arguments) if arguments.worker else lab(arguments.ceph_version)
