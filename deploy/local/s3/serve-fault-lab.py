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
import os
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
        class GatewayServer(ThreadingHTTPServer):
            # The transport probes eight simultaneous writers; the stdlib's
            # five-connection backlog can drop the probe before any outage.
            request_queue_size = 128
        self.server = GatewayServer(('127.0.0.1', 0), Handler)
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



def operator_switch(endpoint, bucket, state):
    """Use the real CLI with only disposable fixture credentials in its environment."""
    env = {'PATH': os.environ.get('PATH', ''), 'PYTHONPATH': str(BASE.ROOT / 'src'),
           'FERRY_S3_ENDPOINT': endpoint, 'FERRY_S3_STATE_BUCKET': bucket,
           'FERRY_S3_ACCESS_KEY_ID': 'testkey', 'FERRY_S3_SECRET_KEY': 'testsecret',
           'FERRY_JOB_TIMEOUT_MINUTES': '5'}
    subprocess.run([sys.executable, '-c',
                    'from ferry.cli import main; raise SystemExit(main())',
                    'switch', 'apply', state, '--reason', 'fixture persistent freeze'],
                   env=env, check=True, stdout=subprocess.DEVNULL)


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
        if stage == 'idle' and seconds == 75:
            operator_switch(endpoint, bucket, 'off')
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
        expired_idle = bool(successor and stage == 'idle')
        if expired_idle:
            assert first.process.wait(timeout=5) != 0, 'expired idle owner did not exit while gateway hangs'
            first.log.flush()
            text = (first.root / 'service.log').read_text()
            assert text.count('ERROR:ferry.service:S3 owner stopped:') == 1, text[-3000:]
            print('PASS: idle owner exits nonzero with one reason while gateway still accepts and hangs', flush=True)
        if not suspend and not expired_idle:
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
            if expired_idle:
                assert successor.get('/healthz')['switches']['apply'] is False
                command(successor, 'apply')
                BASE.wait_for('shared freeze reason on successor',
                              lambda: any('fixture persistent freeze' in row['body'] for row in comments(successor)))
                assert not (successor.root / 'apply-dispatched').exists()
                restarted = BASE.Child(root / 'restarted', endpoint, bucket, apply_lab=True)
                children.append(restarted)
                BASE.wait_for('restarted process is healthy standby',
                              lambda: restarted.get('/healthz')['standby'] is True)
                stop(successor)
                BASE.wait_for('restarted standby takes released lease', restarted.active)
                assert restarted.get('/healthz')['switches']['apply'] is False
                operator_switch(endpoint, bucket, 'on')
                BASE.wait_for('operator on write observed',
                              lambda: restarted.get('/healthz')['switches']['apply'] is True)
                print('PASS: shared CLI freeze survives takeover; restarted standby later owns and observes on', flush=True)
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


def idle_phase_case(root, endpoint, phase):
    root.mkdir()
    gateway = HangingGateway(endpoint)
    child = None
    try:
        bucket = 'idle-phase-' + uuid.uuid4().hex
        state = BASE.remote(endpoint, bucket)
        BASE.wait_for('phase fixture bucket', lambda: state.store._request('PUT', '')[0] == 200)
        BASE.Persistence(state).initialize()
        child = BASE.Child(root / 'owner', gateway.endpoint, bucket,
                           hold_recovery=phase.startswith('recovering'), operator_open=phase == 'operator',
                           release_hang=phase == 'release-stop')
        if phase == 'release-stop':
            BASE.wait_for('release fixture ready', child.active)
        else:
            marker = 'recovering' if phase.startswith('recovering') else 'operator-opened'
            BASE.wait_for('phase marker', lambda: (child.root / marker).exists())
        gateway.hang.set()
        started = time.monotonic()
        if phase.endswith('-stop'):
            child.process.send_signal(signal.SIGTERM)
        if phase != 'release-stop':
            time.sleep(45)
            assert child.get('/healthz')['standby'] is True
        assert child.process.wait(timeout=80 if phase == 'release-stop' else 35) != 0
        elapsed = time.monotonic() - started
        assert elapsed < 75, elapsed
        child.log.flush()
        text = (child.root / 'service.log').read_text()
        assert text.count('ERROR:ferry.service:S3 owner stopped:') == 1, text[-3000:]
        print(f'PASS: {phase} owner exits while gateway remains hanging, elapsed={elapsed:.1f}s', flush=True)
    finally:
        gateway.hang.clear()
        if child is not None:
            stop(child)
        gateway.close()


def standby_race_case(root, endpoint):
    root.mkdir()
    barrier = root / 'barrier'
    barrier.mkdir()
    children = []
    try:
        bucket = 'standby-race-' + uuid.uuid4().hex
        state = BASE.remote(endpoint, bucket)
        BASE.wait_for('race fixture bucket', lambda: state.store._request('PUT', '')[0] == 200)
        BASE.Persistence(state).initialize()
        owner = BASE.Child(root / 'owner', endpoint, bucket)
        children.append(owner)
        BASE.wait_for('race initial owner', owner.active)
        contenders = [BASE.Child(root / name, endpoint, bucket, claim_race=barrier)
                      for name in ('one', 'two')]
        children.extend(contenders)
        for child in contenders:
            BASE.wait_for('healthy standby before race', lambda: child.get('/healthz')['standby'])
        stop(owner)
        def owners():
            active = []
            for child in contenders:
                try:
                    if child.active():
                        active.append(child)
                except OSError:
                    pass
            return active if len(active) == 1 else None
        active = BASE.wait_for('one race winner', owners, seconds=30)
        winner = active[0]
        loser = next(child for child in contenders if child is not winner)
        BASE.wait_for('lost-race log', lambda: 'another standby claimed S3 ownership' in
                      (loser.root / 'service.log').read_text(), seconds=10)
        assert loser.process.poll() is None and loser.get('/healthz')['standby']
        stop(winner)
        BASE.wait_for('race loser later takes released lease', loser.active, seconds=30)
        print('PASS: two real standbys race; loser stays healthy and later owns', flush=True)
    finally:
        for child in children:
            stop(child)


def signing_hang_case(root, endpoint, *, healthy_stop=False):
    root.mkdir()
    gateway = HangingGateway(endpoint)
    child = None
    request_thread = None
    answer = {}
    try:
        bucket = 'signing-hang-' + uuid.uuid4().hex
        state = BASE.remote(endpoint, bucket)
        BASE.wait_for('signing fixture bucket', lambda: state.store._request('PUT', '')[0] == 200)
        BASE.Persistence(state).initialize()
        child = BASE.Child(root / 'owner', gateway.endpoint, bucket, signing_hang=True)
        BASE.wait_for('signing fixture readiness', child.active)
        def request():
            try:
                data = (child.root / 'operator-request.json').read_bytes()
                query = urllib.request.Request(f'http://127.0.0.1:{child.port}/api/runs', data,
                    {'Authorization': 'Bearer fixture-identity', 'Content-Type': 'application/json'}, method='POST')
                with urllib.request.urlopen(query, timeout=100) as response:
                    answer['body'] = response.read().decode()
            except (OSError, http.client.HTTPException) as error:
                answer['error'] = type(error).__name__
        request_thread = threading.Thread(target=request, daemon=True)
        request_thread.start()
        BASE.wait_for('operator request held in signer', lambda: (child.root / 'signing').exists())
        gateway.hang.set()
        started = time.monotonic()
        if healthy_stop:
            child.process.send_signal(signal.SIGTERM)
        assert child.process.wait(timeout=80) == 1
        elapsed = time.monotonic() - started
        assert elapsed < 75, elapsed
        request_thread.join(5)
        assert not request_thread.is_alive() and 'certificate' not in answer.get('body', ''), answer
        assert not Path((child.root / 'private-path').read_text()).exists()
        child.log.flush()
        text = (child.root / 'service.log').read_text()
        assert text.count('ERROR:ferry.service:S3 owner stopped:') == 1, text[-3000:]
        print(f'PASS: real operator HTTP request hangs in signing; healthy_stop={healthy_stop}, bounded exit1/no credential/private cleanup, elapsed={elapsed:.1f}s', flush=True)
    except BaseException:
        if child is not None:
            child.log.flush()
            print((child.root / 'service.log').read_text()[-5000:], file=sys.stderr)
        raise
    finally:
        gateway.hang.clear()
        if child is not None:
            stop(child)
        if request_thread is not None:
            request_thread.join(5)
        gateway.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--ceph-version', default='v20.2.4')
    parser.add_argument('--quick', action='store_true')
    parser.add_argument('--idle-only', action='store_true')
    parser.add_argument('--lifecycle-only', action='store_true')
    parser.add_argument('--signing-only', action='store_true')
    args = parser.parse_args()
    name = 'ferry-serve-fault-' + uuid.uuid4().hex[:10]
    with tempfile.TemporaryDirectory(prefix='ferry-fault-proof-') as directory:
        root = Path(directory)
        try:
            subprocess.run(['docker', 'run', '--detach', '--name', name, '--publish', '127.0.0.1::8000',
                '--entrypoint', 'bash', '--volume', str(BASE.ROOT / 'deploy/local/s3/start-ceph.sh') + ':/start-ceph.sh:ro',
                'quay.io/ceph/ceph:' + args.ceph_version, '/start-ceph.sh'], check=True, stdout=subprocess.DEVNULL)
            endpoint = 'http://' + subprocess.check_output(['docker', 'port', name, '8000/tcp'], text=True).strip()
            probe = BASE.remote(endpoint, 'probe-' + uuid.uuid4().hex)
            BASE.wait_for('Ceph gateway', lambda: probe.store._request('PUT', '')[0] == 200)
            if args.signing_only:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(signing_hang_case, root / 'signing', endpoint),
                               pool.submit(signing_hang_case, root / 'signing-stop', endpoint, healthy_stop=True)]
                    for future in futures:
                        future.result()
            elif args.lifecycle_only:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = [pool.submit(idle_phase_case, root / phase, endpoint, phase)
                               for phase in ('operator', 'recovering', 'recovering-stop', 'release-stop')]
                    for future in futures:
                        future.result()
                standby_race_case(root / 'race', endpoint)
            elif args.idle_only:
                hanging_case(root / 'idle-owner', endpoint, 75, 'idle')
            else:
                gateway_pause_case(root / 'pause', endpoint, name)
            if not args.quick and not args.idle_only and not args.lifecycle_only and not args.signing_only:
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
