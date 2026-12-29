"""An operator's apply that is cut off by Ctrl-C, SIGTERM or a lost lease: the real CLI against the real run API."""
import io, json, os, signal, subprocess, threading, time, urllib.error
from contextlib import closing
import pytest
from test_runs import api, signer
from test_operator import run_operator

BODY = '''
import subprocess, time
# what a task leaves on a host: a module that no kill of Ansible's process group reaches
subprocess.Popen([sys.executable, "-c", "import time,pathlib;time.sleep(4);pathlib.Path(%r).write_text('module ended')"],
                 start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
open(%r, "w").write("started")
time.sleep(60)
'''

@pytest.mark.parametrize("how", ["ctrl-c", "sigterm", "lease"])
def test_interrupted_apply_blocks(api, tmp_path, monkeypatch, how):
    if api.svc.settings.mode == 'run-only': pytest.skip('same path')
    started, ended = tmp_path / 'started', tmp_path / 'module-ended'
    calls = []
    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): pass
    class Opener:
        def open(self, req, **kw):
            if req.get_method() == "GET":
                return closing(io.BytesIO(b'{"api":5,"version":"0.5.0","features":["run.tags","run.skip_tags","run.limit_checked","run.known_hosts"]}'))
            path = '/api' + req.full_url.split('/api', 1)[1]
            data = json.loads(req.data)
            if path == '/api/runs':
                data['sha'] = api.sha; data['inventory'] = 'homelab'
            if how == 'lease' and path.endswith('/lease'):
                calls.append((path[-8:], 'lost')); raise OSError('one renewal lost')
            status, out = api.request(path, data)
            calls.append((path[-7:], status, data.get('ok')))
            if status >= 300: raise urllib.error.HTTPError(req.full_url, status, 'x', {}, io.BytesIO(json.dumps(out).encode()))
            if 'lease_expires_at' in out: out = {**out, 'lease_expires_at': time.time() + (6 if how == 'lease' else 300)}
            return Resp(json.dumps(out).encode())
    def cut():
        while not started.exists(): time.sleep(0.05)
        if how != 'lease': os.kill(os.getpid(), signal.SIGINT if how == 'ctrl-c' else signal.SIGTERM)
    threading.Thread(target=cut, daemon=True).start()
    rc, _ = run_operator(tmp_path, monkeypatch, BODY % (str(ended), str(started)), opener=Opener(), apply=True)
    print(how, 'exit', rc, calls)
    assert started.exists() and not ended.exists(), 'the module still works on the host'
    blocks = api.svc.state.blocks()
    print('blocks', blocks, 'locks', api.locks.count())
    if not api.svc.state.blocks(): api.now += 61      # the lease (mended CLI: no finish report)
    status, answer = api.request()
    print('the next apply ->', status, sorted(answer))
    assert status == 409
