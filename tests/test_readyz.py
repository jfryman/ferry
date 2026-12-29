"""Readiness and admission share one decision in local and S3 service modes."""
from http.server import ThreadingHTTPServer
import threading
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest
from ferry.service import make_handler, STANDBY, STOPPING
from test_service import World


@pytest.mark.parametrize('storage', ['sqlite', 's3'])
@pytest.mark.parametrize('condition', ['ready', 'stopping', 'standby', 'unavailable'])
def test_readiness_matches_receive_and_keeps_liveness(repo, tmp_path, storage, condition):
    world = World(repo, tmp_path / 'world')
    service = world.svc
    if storage == 's3':
        service.state.persistence = SimpleNamespace(ready=lambda: condition != 'unavailable', accepting=lambda: condition != 'unavailable',
            intake=__import__('contextlib').nullcontext, request_scan=lambda: None,
            switch_values={name: {'on': True, 'reason': ''} for name in ('apply', 'autoplan')})
    service.standby = condition == 'standby'
    if condition == 'stopping':
        service.stopping.set()
    service.handle_request = lambda headers, body: (200, 'ready')
    expected = ((503, STOPPING) if condition == 'stopping' else
                (503, STANDBY) if condition == 'standby' or
                (storage == 's3' and condition == 'unavailable') else (200, 'ready'))
    assert service.receive({}, b'') == expected
    server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(service))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        url = f'http://127.0.0.1:{server.server_port}'
        try:
            response = urllib.request.urlopen(url + '/readyz')
        except urllib.error.HTTPError as error:
            response = error
        with response:
            assert (response.status, response.read().decode().strip()) == expected
        with urllib.request.urlopen(url + '/healthz') as response:
            assert response.status == 200
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
