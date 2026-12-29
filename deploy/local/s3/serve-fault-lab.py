#!/usr/bin/env python3
"""Exercise S3 apply failures using real service/Ansible processes and Ceph 20.2.4.

Why: connection-refused tests miss the gateway that accepts and never answers.
Who: developers with Docker and the existing Python/Ansible test environment.
Usage: PYTHONPATH=src python deploy/local/s3/serve-fault-lab.py [--quick]
Changes: owns a uniquely named disposable Ceph container, loopback proxy, synthetic
repositories and child processes. No production endpoints or credentials. --quick
runs gateway pause/restart and refused-push recovery; default adds all six 45/75s
hanging-gateway cases and a SIGSTOP takeover. Code-host responses are fixtures.
"""
import argparse
import importlib.util
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

SPEC = importlib.util.spec_from_file_location('serve_process_lab', Path(__file__).with_name('serve-process-lab.py'))
BASE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BASE)
from test_service import sign


class HangingGateway:
    """Each selected request accepts TCP but never receives an HTTP response."""
    def __init__(self, endpoint):
        target = urllib.parse.urlsplit(endpoint)
        self.hang = threading.Event()
        self.done = threading.Event()
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def request(self):
                if owner.hang.is_set():
                    owner.done.wait(180)
                    self.close_connection = True
                    return
                body = self.rfile.read(int(self.headers.get('Content-Length', '0')))
                connection = http.client.HTTPConnection(target.hostname, target.port, timeout=20)
                try:
                    connection.request(self.command, self.path, body, dict(self.headers))
                    answer = connection.getresponse()
                    data = answer.read()
                    self.send_response(answer.status)
                    for key, value in answer.getheaders():
                        if key.lower() not in ('connection', 'transfer-encoding', 'content-length'):
                            self.send_header(key, value)
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (OSError, http.client.HTTPException):
                    self.close_connection = True
                finally:
                    connection.close()
            do_GET = request
            do_PUT = request
            do_HEAD = request
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.endpoint = f'http://127.0.0.1:{self.server.server_port}'

    def close(self):
        self.done.set()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


def command(child, action, *, expect=202):
    request = json.loads((child.root / 'request.json').read_text())
    payload = json.loads(request['body'])
    payload['comment']['body'] = payload['comment']['body'].replace('/ferry plan', '/ferry ' + action)
    payload['comment']['id'] += time.monotonic_ns() % 100000000
    body = json.dumps(payload).encode()
    headers = {'X-GitHub-Event': 'issue_comment', 'X-GitHub-Delivery': uuid.uuid4().hex,
               'X-Hub-Signature-256': sign(body)}
    query = urllib.request.Request(f'http://127.0.0.1:{child.port}/webhook', body, headers, method='POST')
    deadline = time.monotonic() + 30
    while True:
        try:
            with urllib.request.urlopen(query, timeout=15) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code
        if status == expect:
            return
        # A short concurrent snapshot can legitimately refuse admission. Redeliver
        # the exact same delivery; the service must have rolled its keys back.
        if status != 503 or expect != 202 or time.monotonic() >= deadline:
            raise AssertionError((action, status, expect))
        time.sleep(0.25)



def jobs_done(child, expected):
    rows = child.get('/jobs')['jobs']
    return rows if len(rows) == expected and all(row['result'] not in ('queued', 'running') for row in rows) else None


def comments(child):
    path = child.root / 'comments.json'
    return json.loads(path.read_text()) if path.exists() else []


def settle(child, expected):
    rows = BASE.wait_for('terminal jobs', lambda: jobs_done(child, expected), seconds=150)
    assert all(row['result'] == 'ok' for row in rows), rows
    return rows


def stop(child):
    if child.process.poll() is None:
        child.process.send_signal(signal.SIGCONT)
        (child.root / 'go').touch()
        (child.root / 'release').touch()
    child.stop()


def fresh(root, endpoint, *, proxy_endpoint=None, hold=False):
    bucket = 'fault-' + uuid.uuid4().hex
    state = BASE.remote(endpoint, bucket)
    BASE.wait_for('fixture bucket', lambda: state.store._request('PUT', '')[0] == 200)
    BASE.Persistence(state).initialize()
    first = BASE.Child(root / 'first', proxy_endpoint or endpoint, bucket, apply_lab=True,
                       hold_before_start=hold)
    try:
        BASE.wait_for('initial readiness', first.active)
        command(first, 'plan')
        settle(first, 1)
        return state, bucket, first
    except BaseException:
        first.log.flush()
        print((first.root / 'service.log').read_text()[-5000:], file=sys.stderr)
        stop(first)
        raise


def gateway_pause_case(root, endpoint, container):
    root.mkdir()
    state, bucket, child = fresh(root, endpoint)
    paused = False
    try:
        command(child, 'apply')
        BASE.wait_for('real apply waiting', lambda: (child.root / 'ansible-running').exists())
        subprocess.run(['docker', 'pause', container], check=True, stdout=subprocess.DEVNULL)
        paused = True
        (child.root / 'release').touch()
        BASE.wait_for('Ansible finished during gateway outage', lambda: (child.root / 'ansible-finished').exists())
        # A finished apply must not yet have a normal result while its store is stopped.
        assert not any('<!-- ferry:apply ' in row['body'] for row in comments(child))
        def refused():
            try:
                return not child.active()
            except urllib.error.HTTPError as error:
                return error.code == 503
        BASE.wait_for('observed admission refusal', refused, seconds=70)
        command(child, 'plan', expect=503)
        (child.root / 'open-change').touch()
        time.sleep(2)
        subprocess.run(['docker', 'unpause', container], check=True, stdout=subprocess.DEVNULL)
        paused = False
        # Recovery scan finds the refused push's head and queues one automatic plan.
        settle(child, 3)
        assert sum('<!-- ferry:apply ' in row['body'] for row in comments(child)) == 1
        assert child.get('/jobs')['inventory_blocks'] == []
        print('PASS: gateway stopped during real apply; saved result once before comment; refused head recovered by scan', flush=True)
    except BaseException:
        child.log.flush()
        diagnostic = (child.root / 'service.log').read_text()
        useful = [line for line in diagnostic.splitlines() if '/jobs HTTP/' not in line]
        print('\n'.join(useful)[-6000:], file=sys.stderr)
        try:
            print(json.dumps(child.get('/jobs')), file=sys.stderr)
        except (OSError, ValueError):
            pass
        print(json.dumps(comments(child))[-4000:], file=sys.stderr)
        raise
    finally:
        if paused:
            subprocess.run(['docker', 'unpause', container], check=False, stdout=subprocess.DEVNULL)
        stop(child)


def hanging_case(root, endpoint, seconds, stage, *, suspend=False):
    root.mkdir()
    gateway = HangingGateway(endpoint)
    children = []
    try:
        state, bucket, first = fresh(root, endpoint, proxy_endpoint=gateway.endpoint,
                                     hold=stage == 'before')
        children.append(first)
        if stage != 'idle':
            command(first, 'apply')
            marker = 'before-start' if stage == 'before' else 'ansible-running'
            BASE.wait_for(marker, lambda: (first.root / marker).exists())
        gateway.hang.set()
        started = time.monotonic()
        if suspend:
            first.process.send_signal(signal.SIGSTOP)
        successor = None
        if seconds == 75:
            successor = BASE.Child(root / 'second', endpoint, bucket, apply_lab=True)
            children.append(successor)
        if stage == 'running' and seconds == 45:
            (first.root / 'release').touch()
        # One bounded wait measures actual wall time; no turn-ending background automation.
        time.sleep(seconds)
        if successor:
            BASE.wait_for('takeover through reachable gateway', successor.active, seconds=25)
            before = state.store.get('state').body
            if stage != 'idle':
                assert successor.get('/jobs')['inventory_blocks'], 'running evidence did not become a block'
        if not suspend:
            try:
                first.active()
                raise AssertionError('old copy stayed ready beyond its 40s owner validity')
            except urllib.error.HTTPError as error:
                assert error.code == 503
        gateway.hang.clear()
        if suspend:
            first.process.send_signal(signal.SIGCONT)
        (first.root / 'go').touch()
        (first.root / 'release').touch()
        if successor:
            assert first.process.wait(timeout=100) != 0
            assert state.store.get('state').body == before, 'fenced owner changed state'
            if stage == 'running':
                late = [row for row in comments(first) if 'late result is saved' in row['body']]
                assert len(late) == 1
                import re
                rid = re.search(r'runs/([A-Za-z0-9_-]+)', late[0]['body'])[1]
                assert state.read_run(rid) is not None
            if stage == 'before':
                assert not (first.root / 'apply-dispatched').exists()
        else:
            BASE.wait_for('confirmed renewal after 45 second outage', first.active, seconds=100)
            if stage == 'running':
                settle(first, 2)
            if stage == 'before':
                rows = BASE.wait_for('pre-start refusal or renewed apply', lambda: jobs_done(first, 2))
                if rows[0]['result'] == 'error':
                    assert not (first.root / 'apply-dispatched').exists()
        elapsed = time.monotonic() - started
        print(f'PASS: {"SIGSTOP" if suspend else "accept-and-hang"} {seconds}s, {stage}: fenced={bool(successor)}, elapsed={elapsed:.1f}s', flush=True)
    except BaseException:
        for child in children:
            child.log.flush()
            print((child.root / 'service.log').read_text()[-3500:], file=sys.stderr)
        raise
    finally:
        gateway.hang.clear()
        for child in children:
            stop(child)
        gateway.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--quick', action='store_true')
    args = parser.parse_args()
    name = 'ferry-serve-fault-' + uuid.uuid4().hex[:10]
    with tempfile.TemporaryDirectory(prefix='ferry-fault-proof-') as directory:
        root = Path(directory)
        try:
            subprocess.run(['docker', 'run', '--detach', '--name', name, '--publish', '127.0.0.1::8000',
                '--entrypoint', 'bash', '--volume', str(BASE.ROOT / 'deploy/local/s3/start-ceph.sh') + ':/start-ceph.sh:ro',
                'quay.io/ceph/ceph:v20.2.4', '/start-ceph.sh'], check=True, stdout=subprocess.DEVNULL)
            endpoint = 'http://' + subprocess.check_output(['docker', 'port', name, '8000/tcp'], text=True).strip()
            probe = BASE.remote(endpoint, 'probe-' + uuid.uuid4().hex)
            BASE.wait_for('Ceph 20.2.4 gateway', lambda: probe.store._request('PUT', '')[0] == 200)
            gateway_pause_case(root / 'pause', endpoint, name)
            if not args.quick:
                for seconds in (45, 75):
                    for stage in ('idle', 'before', 'running'):
                        hanging_case(root / f'hang-{seconds}-{stage}', endpoint, seconds, stage)
                hanging_case(root / 'sigstop', endpoint, 75, 'running', suspend=True)
        finally:
            subprocess.run(['docker', 'rm', '--force', name], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print('PASS: all owned service processes, proxy listeners and Ceph container cleaned', flush=True)


if __name__ == '__main__':
    main()
