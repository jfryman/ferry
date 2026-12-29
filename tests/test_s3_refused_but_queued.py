"""What: every save while a `/ferry apply` comment is taken in fails once, in turn. Is the answer true?
Why: 3 of 150 applies in the delay table failed "exactly one Ansible run".
Prints what it saw with pytest -s. Fakes only.
"""
import pytest
from test_restart import kind  # noqa: F401
from test_s3_failed_saves import world

def test_a_503_means_that_nothing_was_queued(kind, repo, tmp_path_factory):  # noqa: F811
    wrong = []
    def once(first):
        side, store, current = world(kind, repo, tmp_path_factory.mktemp("w"))
        svc = side.svc
        try:
            before, runs = len(side.bodies()), len(side.runner.requests)
            headers_and = {}
            real = svc.handle_request
            store.saves, store.first, store.times = 0, first, 1
            status, text = through_receive(side, "/ferry apply homelab")
            saves, store.first = store.saves, None
            current.persist()
            queued = svc.jobs.qsize()
            if queued: side.w.drain()
            ran = len(side.runner.requests) - runs
            if status == 503 and queued: wrong.append((first, status, text, ran, side.bodies()[before][:60]))
            return saves
        finally:
            store.first = None; current.release()
    n = once(None)
    for step in range(1, n + 1): once(step)
    print(f"\n{kind}: {n} saves per comment; 503 although queued at: {wrong}")
    assert not wrong

def through_receive(side, command):
    """As HTTP does: receive(), not handle(), so that Away becomes a 503."""
    svc, seen = side.svc, []
    real = svc.handle
    def handle(*args):
        from ferry.s3state import Away
        try: seen.append(real(*args))
        except Away: seen.append((503, "Away -> 503 in _receive"))
        return seen[-1]
    svc.handle = handle
    try: side.say(command)
    finally: svc.handle = real
    return seen[-1]
