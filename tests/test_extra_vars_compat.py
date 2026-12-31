"""Off-by-default call/marker vectors captured from main at 3916a23."""
import json
import os
import uuid
from collections import Counter
from pathlib import Path

import pytest

from ferry import render
from test_restart import Restartable, kind
from test_service import clean_run


def check_snapshot(actual, key):
    expected = json.loads((Path(__file__).parent / 'fixtures' / 'extra-vars-off-default.json').read_text())
    assert actual == expected[key]


@pytest.mark.parametrize('named', [False, True])
def test_without_setting_calls_and_marker_bytes_match_main(kind, named, repo, tmp_path, monkeypatch):
    # The markers hold commit hashes: no signing or other settings of the machine's own Git.
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_AUTHOR_DATE', '2026-12-30T12:00:00+00:00')
    monkeypatch.setenv('GIT_COMMITTER_DATE', '2026-12-30T12:00:00+00:00')
    monkeypatch.setattr(uuid, 'uuid4', lambda: uuid.UUID(int=1))
    if named:
        path = repo / 'ferry.yaml'
        path.write_text('playbooks:\n  - {name: site, path: site.yml}\n' + path.read_text())
    side = Restartable(kind, repo, tmp_path, runs=[clean_run(), clean_run()])
    side.planned()
    side.say('/ferry apply')
    assert side.one()['ok']
    calls = side.w.gl.calls if side.gitlab else side.w.gh.calls
    counts = Counter((method, path) for method, path, *_ in calls)
    markers = [body.rstrip().splitlines()[-1] for body in side.bodies()
               if render.trusted_marker(body, side.svc.marker_key())]
    actual = {'calls': [[method, path, count] for (method, path), count in sorted(counts.items())],
              'markers': markers}
    check_snapshot(actual, f'{kind}-{named}')
