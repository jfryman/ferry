"""An operator's run (`ferry run`) whose start can't be saved is over: no lock, no row, and the next one starts."""
import shutil
import time
from types import SimpleNamespace

import pytest

from test_runs import api, signer  # noqa: F401
from test_s3serve_audit import AuditS3, configure

from ferry.runs import Runs


@pytest.mark.parametrize("times", [1, 2, 9])
@pytest.mark.parametrize("action", ["check", "apply"])
@pytest.mark.parametrize("service", ["webhook", "run-only"])
def test_a_start_that_cannot_be_saved_leaves_nothing(repo, tmp_path_factory, monkeypatch, signer, service, action, times):  # noqa: F811
    tmp_path, answers = tmp_path_factory.mktemp("steps"), []

    def start(path, first):
        fresh = shutil.copytree(repo, path / "repo")
        w = api.__wrapped__(SimpleNamespace(param=service), fresh, path, monkeypatch, signer)
        store = AuditS3()
        current = configure(w, store)
        current.START_WAIT = 0  # how long a start waits is test_s3_slow_store's subject
        svc, saves, save = w.svc, [0], current.remote.save
        svc.runs = Runs(svc, svc.runs.verifier)
        svc.runs.initialize()
        w.payload["mode"] = action

        def counted(path):
            saves[0] += 1
            store.away = first is not None and first <= saves[0] < first + times
            try:
                return save(path)
            finally:
                store.away = False

        try:
            current.persist()
            current.remote.save = counted
            status, reply = w.request()
            steps, first = saves[0], None
            current.persist()
            current.remote.renew()  # as its thread does every 10 s
            for _ in range(200):  # the recovery thread needs a moment
                if current.ready() and current.accepting():
                    break
                time.sleep(.05)
            where = f"{status} {reply} after {steps} saves"
            answers.append(status)
            if status != 201:
                assert svc.locks.get("homelab") is None, where
                assert not svc.runs.inflight and svc.state.blocks() == [], where
                assert w.request()[0] == 201, where
            assert svc.locks.get("homelab").holder.startswith("run:"), where
            return steps
        finally:
            first = None
            current.release()

    steps = start(tmp_path / "none", None)
    assert answers == [201] and steps >= 3
    for step in range(1, steps + 1):
        start(tmp_path / str(step), step)
    assert 503 in answers[1:]
