#!/usr/bin/env python3
"""Move a real ferry's state into S3 and back, with released versions on the file's side.

Why: the unit tests move a state between two models of this version. This lab starts real processes of
released versions, which know nothing of the move, and lets real Ansible apply the plans that were open.
Who: maintainers, with git, Docker (or --endpoint) and the test environment.
Usage: PYTHONPATH=src python deploy/local/s3/move-process-lab.py [--endpoint URL] [--rounds N]
Changes: one uniquely named disposable Ceph container (none with --endpoint, then buckets move-* in that
store, access key testkey), temporary files and child processes. No production access or real keys.
The code-host API is a fixture that keeps its comments in a file; Git, HTTP, Ansible, SQLite, S3 are real.
"""
import argparse
from contextlib import closing
import http.client
import inspect
import json
import os
from pathlib import Path
import random
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[3]
FILE_VERSION, LOCKLESS_VERSION = 'v0.19.0', 'v0.17.5'  # the first has the owner lock, the second doesn't
PLAYBOOK = '''- hosts: all
  gather_facts: false
  tasks:
    - ansible.builtin.set_fact: {ferry_defer: {reasons: [printing], until: "2027-06-01T00:00:00Z"}}
      when: inventory_hostname == 'printer-1'
    - ansible.builtin.fail: {msg: "FERRY_HOST_BUSY: printing"}
      when: inventory_hostname == 'printer-1'
    - ansible.builtin.copy: {content: "managed\\n", dest: "LAB/{{ inventory_hostname }}.conf"}
'''


def worker(args):
    """One `ferry serve` of whatever version PYTHONPATH names, on the file or on S3."""
    import logging
    logging.basicConfig(level=logging.INFO)
    from test_service import World, sign, R
    from ferry.locks import SQLiteLocks
    from ferry.runner import AnsibleRunner
    from ferry.service import Service, Settings, serve
    from ferry.state import SQLiteState
    root, shared = Path(args.directory), Path(args.shared)
    repo = root / 'repo'
    inventory = repo / 'inventories/homelab'
    inventory.mkdir(parents=True)
    (repo / 'ferry.yaml').write_text('inventories:\n  - {name: homelab, path: inventories/homelab}\napply:\n  max_plan_age_hours: 24\n')
    (inventory / 'hosts.yml').write_text('all: {hosts: {ntp-1: {}, printer-1: {}}, vars: {ansible_connection: local}}\n')
    (repo / 'site.yml').write_text(PLAYBOOK.replace('LAB', str(shared)))
    # Every process makes the same commits: same content, same dates, same ids.
    world = World(repo, root / 'world')
    world.reviews.append({'user': {'login': 'james'}, 'state': 'APPROVED', 'commit_id': world.sha})
    store = shared / 'comments.json'

    def keep():
        store.write_text(json.dumps(world.comments))

    def post(query, data):
        answer = post_comment(query, data)
        keep()
        return answer

    def edit(comment, data):
        answer = edit_comment(comment, data)
        keep()
        return answer
    post_comment, edit_comment, world._edit = world._post, world._edit, edit
    world.gh.routes[('POST', f'{R}/issues/1/comments')] = post
    if store.exists():
        world.comments += json.loads(store.read_text())
        world._comment_ids = max((c['id'] for c in world.comments), default=0)
        for comment in world.comments:
            world.gh.routes[('PATCH', f"{R}/issues/comments/{comment['id']}")] = (
                lambda q, d, c=comment: edit(c, d))
    if args.file:
        if 'deferred' in inspect.signature(SQLiteState).parameters:
            state = SQLiteState(args.file, deferred=True)
            stores = dict(state=state, locks=SQLiteLocks(args.file, owner=state))
        else:
            stores = dict(state=SQLiteState(args.file), locks=SQLiteLocks(args.file))
    else:
        from ferry.s3move import refuse_moved_bucket
        from ferry.s3serve import stores as s3_stores
        remote = remote_state(args.endpoint, args.bucket)
        refuse_moved_bucket(remote)
        stores = s3_stores(remote)

    def runner(checkout, marker, env):
        return AnsibleRunner(checkout, marker, env=env,
                             ansible_playbook=str(Path(sys.executable).parent / 'ansible-playbook'))
    service = Service(settings=Settings(repo='acme/ansible', job_timeout_minutes=5, galaxy='skip',
                                        catchup_interval_minutes=0),
                      vcs=world.svc.vcs, workspace=world.svc.workspace, secret=b'whsec', runner_factory=runner,
                      clock=world.svc.clock, **stores)
    # Only the first process hears of the change. Later ones know its head from the state, or refuse /ferry apply.
    requests = {'opened': ('pull_request', world.pr_event())}
    for number, command in enumerate(('plan', 'apply')):
        comment = world.comment_event(f'/ferry {command}', cid=1000 + args.port * 2 + number)
        requests[command] = 'issue_comment', comment
    for name, (event, payload) in requests.items():
        body = json.dumps(payload).encode()
        (root / name).write_text(json.dumps({'event': event, 'body': body.decode(), 'signature': sign(body)}))
    serve(service, '127.0.0.1', args.port)


def remote_state(endpoint, bucket):
    from ferry.s3state import S3State
    from ferry.s3store import S3Store
    return S3State(S3Store(endpoint, bucket, lambda: ('testkey', 'testsecret', None)))


def wait_for(description, function, seconds=120):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = function()
            if result:
                return result
        except (OSError, RuntimeError, ValueError):
            pass
        time.sleep(.25)
    raise AssertionError('timed out: ' + description)


class Lab:
    def __init__(self, root, endpoint, name):
        self.root, self.endpoint = root / name, endpoint
        self.shared, self.file = self.root / 'shared', self.root / 'state/locks.db'
        self.shared.mkdir(parents=True)
        self.file.parent.mkdir()
        self.bucket = 'move-' + uuid.uuid4().hex
        assert remote_state(endpoint, self.bucket).store._request('PUT', '')[0] == 200
        self.children = []

    def start(self, version, *, s3=False):
        child = Child(self, version, s3)
        self.children.append(child)
        return child

    def move(self, command, *, ok=True, wait=True, apart=False):
        env = {**os.environ, 'PYTHONPATH': str(ROOT / 'src'), 'FERRY_LOCK_DB': str(self.file),
               'FERRY_JOB_TIMEOUT_MINUTES': '5', 'FERRY_S3_ENDPOINT': self.endpoint,
               'FERRY_S3_STATE_BUCKET': self.bucket, 'FERRY_S3_ACCESS_KEY': 'testkey',
               'FERRY_S3_SECRET_KEY': 'testsecret'}
        # Apart: as from another container, where /proc doesn't show the other processes.
        blind = 'import sys; from ferry import cli, s3move; s3move._open_elsewhere = lambda paths: []; '
        code = (blind if apart else 'import sys; from ferry import cli; ') + 'sys.exit(cli.main(sys.argv[1:]))'
        process = subprocess.Popen([sys.executable, '-c', code, command], env=env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if not wait:
            return process
        text = process.communicate(timeout=120)[0]
        print(f'$ ferry {command}\n' + ''.join(f'    {line}\n' for line in text.splitlines()), end='', flush=True)
        assert (process.returncode == 0) is ok and 'Traceback' not in text
        return text

    def rows(self):
        with closing(sqlite3.connect(self.file)) as db:
            # Columns by name: the ferry on S3 adds one to jobs that the released version doesn't have.
            return {table: sorted(map(repr, db.execute(f'SELECT {columns} FROM {table}'))) for table, columns in
                    dict(locks='*', jobs='id, action, pr, sha, user, inventory, result, started', deferred='*',
                         applied='*', deliveries='*', heads='*', pushers='*', sqlite_sequence='*').items()}

    def show(self):
        for child in self.children:
            lines = [line for line in child.text().splitlines() if '"GET /' not in line]
            print(f'--- {child.root.name}', *lines[-25:], sep='\n', file=sys.stderr)
        comments = self.shared / 'comments.json'
        if comments.exists():
            print(*(c['body'][:400] for c in json.loads(comments.read_text())[-2:]), sep='\n---\n', file=sys.stderr)

    def stop(self):
        for child in self.children:
            child.stop()


class Child:
    def __init__(self, lab, version, s3):
        self.lab, self.root = lab, lab.root / f'{version}-{len(lab.children)}'
        self.root.mkdir()
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            self.port = listener.getsockname()[1]
        tree = ROOT if version == 'here' else lab.root.parent / version
        place = ['--endpoint', lab.endpoint, '--bucket', lab.bucket] if s3 else ['--file', str(lab.file)]
        self.log = (self.root / 'service.log').open('w')
        self.process = subprocess.Popen(
            [sys.executable, __file__, '--worker', '--directory', str(self.root), '--shared', str(lab.shared),
             '--port', str(self.port), *place], stdout=self.log, stderr=subprocess.STDOUT,
            env={**os.environ, 'PYTHONPATH': f'{tree}/src:{tree}/tests', 'GIT_AUTHOR_DATE': '2026-01-01T00:00:00Z',
                 'GIT_COMMITTER_DATE': '2026-01-01T00:00:00Z',
                 'GIT_CONFIG_GLOBAL': os.devnull})  # a signature would make each commit differ

    def get(self, path):
        with urllib.request.urlopen(f'http://127.0.0.1:{self.port}{path}', timeout=3) as response:
            return json.load(response)

    def text(self):
        return (self.root / 'service.log').read_text()

    def ready(self):
        wait_for('a working service', lambda: self.process.poll() is not None or
                 not self.get('/healthz').get('standby', False))
        assert self.process.poll() is None, self.text()[-3000:]
        return self

    def refused(self, *reasons):
        assert self.process.wait(timeout=60) != 0
        last = self.text().strip().splitlines()[-1]
        assert any(reason in last for reason in reasons), last
        return last

    def ask(self, command):
        request = json.loads((self.root / command).read_text())
        query = urllib.request.Request(f'http://127.0.0.1:{self.port}/webhook', request['body'].encode(),
                                       {'X-GitHub-Event': request['event'], 'X-GitHub-Delivery': uuid.uuid4().hex,
                                        'X-Hub-Signature-256': request['signature']}, method='POST')
        try:
            with urllib.request.urlopen(query, timeout=10) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()
        except (OSError, http.client.HTTPException):
            return 0, 'nothing, it dropped the connection'

    def job(self, command, number):
        status, text = self.ask(command)
        assert status == 202, text

        def finished():
            return next((row for row in self.get('/jobs')['jobs'] if row['id'] == number), None)
        row = wait_for(f'{command} as job {number}', finished)
        assert (row['action'], row['result']) == ('apply' if command == 'apply' else 'plan', 'ok'), (row, self.text()[-3000:])

    def stop(self):
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.log.close()


def there_and_back(root, endpoint):
    lab = Lab(root, endpoint, 'there-and-back')
    conf = lab.shared / 'ntp-1.conf'
    try:
        first = lab.start(FILE_VERSION).ready()
        first.job('opened', 1)
        first.job('apply', 2)
        conf.unlink()  # so that the next plan has something to do
        first.job('plan', 3)
        before = lab.rows()
        assert len(before['locks']) == len(before['deferred']) == 1
        assert 'a ferry works on' in lab.move('s3-import', ok=False)
        assert lab.rows() == before
        print(f'PASS: {FILE_VERSION} left running on purpose is seen, nothing changed', flush=True)
        first.stop()
        before = lab.rows()
        lab.move('s3-import')
        print(f'PASS: {FILE_VERSION} started again on the file ends with:',
              lab.start(FILE_VERSION).refused('file is not a database'), flush=True)
        print('PASS: this version there ends with:', lab.start('here').refused('ferry s3-export'), flush=True)
        second = lab.start('here', s3=True).ready()
        assert len(second.get('/jobs')['jobs']) == 3 and not conf.exists()
        second.job('apply', 4)
        assert conf.read_text() == 'managed\n'
        print(f'PASS: the plan of {FILE_VERSION} was applied by the ferry on S3, as job 4', flush=True)
        conf.unlink()
        second.job('plan', 5)
        assert 'renewed its lease' in lab.move('s3-export', ok=False)
        second.stop()
        lab.move('s3-export')
        after = lab.rows()
        assert after['locks'] == before['locks'] and after['deferred'] == before['deferred']
        assert set(before['deliveries']) < set(after['deliveries']) and set(before['jobs']) < set(after['jobs'])
        print('PASS: the same lock and deferred host, every earlier job and delivery', flush=True)
        print('PASS: a ferry on that bucket ends with:',
              lab.start('here', s3=True).refused('moved back into the file'), flush=True)
        lab.start(FILE_VERSION).ready().job('apply', 6)
        assert conf.read_text() == 'managed\n'
        print(f'PASS: the plan of the ferry on S3 was applied by {FILE_VERSION} on the file, as job 6', flush=True)
    except BaseException:
        lab.show()
        raise
    finally:
        lab.stop()


def forgotten(root, endpoint):
    """A version without the owner lock runs on. Beside it the command sees its open file. From another
    container it sees nothing, so what counts is that the old process can't do anything any more."""
    lab = Lab(root, endpoint, 'forgotten')
    conf = lab.shared / 'ntp-1.conf'
    try:
        old = lab.start(LOCKLESS_VERSION).ready()
        old.job('opened', 1)
        assert 'has' in lab.move('s3-import', ok=False)
        print(f'PASS: {LOCKLESS_VERSION} left running is seen from the same container', flush=True)
        lab.move('s3-import', apart=True)
        assert old.process.poll() is None
        new = lab.start('here', s3=True).ready()
        answer = old.ask('apply')
        time.sleep(10)
        assert not conf.exists() and old.process.poll() is None
        said = next((line for line in reversed(old.text().splitlines()) if 'Error' in line), 'nothing')
        print(f'PASS: {LOCKLESS_VERSION} runs on unseen, is asked to apply, answers {answer[1]!r} and applies nothing; '
              f'its log says: {said}', flush=True)
        new.job('apply', 2)
        assert conf.exists()
        print('PASS: the ferry on S3 applies the same plan', flush=True)
    except BaseException:
        lab.show()
        raise
    finally:
        lab.stop()


def killed(root, endpoint, rounds):
    """SIGKILL at a random moment of the real commands. Unit tests do it at every line, against a model."""
    from ferry.locks import SQLiteLocks, new_lock
    from ferry.state import SQLiteState
    generator, seen, length = random.Random(1), {}, {}
    for number in range(rounds + 1):
        lab = Lab(root, endpoint, f'killed-{number}')
        state = SQLiteState(lab.file)
        state.record_job(dict(action='plan', result='ok'))
        SQLiteLocks(lab.file).try_acquire(new_lock('homelab', 1, 'a' * 40, 'alice'))
        before = lab.rows()
        for command in ('s3-import', 's3-export'):
            process, started = lab.move(command, wait=False), time.monotonic()
            if number == 0:  # the first one runs through and says how long it takes here
                process.communicate(timeout=120)
                length[command] = time.monotonic() - started
                continue
            time.sleep(generator.uniform(.3, 1) * length[command])
            process.kill()
            process.communicate()
            file, bucket = file_starts(lab.file), bucket_starts(lab)
            assert not (file and bucket), (number, command)
            left = 'file' if file else 'S3' if bucket else 'none'
            seen[command, left] = seen.get((command, left), 0) + 1
            again = lab.move(command, wait=False)
            text = again.communicate(timeout=120)[0]
            assert again.returncode == 0, text
            assert (file_starts(lab.file), bucket_starts(lab)) == (command == 's3-export', command == 's3-import')
        assert lab.rows() == before
    print(f'PASS: {rounds} times each way, killed and run again; startable after the kill:', seen, flush=True)


def file_starts(path):
    try:
        with closing(sqlite3.connect(path)) as db:
            return bool(db.execute('SELECT count(*) FROM locks').fetchone())
    except sqlite3.DatabaseError:
        return False


def bucket_starts(lab):
    """Read only: a lease with exactly the fields that S3State accepts, beside a state."""
    store = remote_state(lab.endpoint, lab.bucket).store
    lease = store.get('lease')
    return bool(lease and store.get('state') and
                set(json.loads(lease.body)) == {'owner', 'epoch', 'length', 'counter', 'released'})


def main(args):
    name = 'ferry-s3-move-' + uuid.uuid4().hex[:10]
    with tempfile.TemporaryDirectory(prefix='ferry-s3-move-') as directory:
        root = Path(directory)
        for version in (FILE_VERSION, LOCKLESS_VERSION):
            (root / version).mkdir()
            archive = subprocess.run(['git', '-C', str(ROOT), 'archive', version, 'src', 'tests'], check=True,
                                     stdout=subprocess.PIPE)
            subprocess.run(['tar', '-x', '-C', str(root / version)], input=archive.stdout, check=True)
        try:
            endpoint = args.endpoint
            if not endpoint:
                subprocess.run(['docker', 'run', '--detach', '--name', name, '--publish', '127.0.0.1::8000',
                                '--entrypoint', 'bash', '--volume',
                                str(ROOT / 'deploy/local/s3/start-ceph.sh') + ':/start-ceph.sh:ro',
                                'quay.io/ceph/ceph:' + args.ceph_version, '/start-ceph.sh'],
                               check=True, stdout=subprocess.DEVNULL)
                endpoint = 'http://' + subprocess.check_output(['docker', 'port', name, '8000/tcp'],
                                                               text=True).strip()
            store = remote_state(endpoint, 'move-' + uuid.uuid4().hex).store
            wait_for('the store', lambda: store._request('PUT', '')[0] == 200)
            there_and_back(root, endpoint)
            forgotten(root, endpoint)
            killed(root, endpoint, args.rounds)
        finally:
            if not args.endpoint:
                subprocess.run(['docker', 'rm', '--force', name], check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--endpoint', help='use this store instead of a Ceph container of its own')
    parser.add_argument('--ceph-version', default='v20.2.4')
    parser.add_argument('--rounds', type=int, default=20)
    for name in ('--directory', '--shared', '--file', '--bucket'):
        parser.add_argument(name, help=argparse.SUPPRESS)
    parser.add_argument('--port', type=int, help=argparse.SUPPRESS)
    arguments = parser.parse_args()
    worker(arguments) if arguments.worker else main(arguments)
