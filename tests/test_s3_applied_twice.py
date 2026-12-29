"""What: the last save of a `/ferry apply` comment's intake takes 8.5 s (the budget is 8), lands, and the comment
is written again after its 503. How often does Ansible run, one after the other or beside each other?
Prints what it saw with pytest -s. Fakes only.
"""
import time
from test_restart import kind  # noqa: F401
from test_s3_failed_saves import world

def test_the_whole_chain(kind, repo, tmp_path_factory):  # noqa: F811
    side, store, current = world(kind, repo, tmp_path_factory.mktemp("w"))
    svc, n, slow_at, save = side.svc, [0], 7, current.remote.save
    from test_service import clean_run
    side.runner.queue = [clean_run() for _ in range(4)] if hasattr(side.runner, "queue") else None
    def slow(path):
        n[0] += 1
        if n[0] == slow_at: time.sleep(8.5)
        return save(path)
    try:
        runs = len(side.runner.requests)
        answers, real = [], svc.handle
        def handle(*args):
            from ferry.s3state import Away
            try:
                with current.intake(): answers.append(real(*args))
            except Away: answers.append((503, "refused"))
            return answers[-1]
        svc.handle = handle
        current.remote.save = slow
        began = time.monotonic(); side.say("/ferry apply homelab"); took = time.monotonic() - began
        waiting = svc.jobs.qsize()
        time.sleep(1); current.remote.renew(); current.persist()
        for _ in range(100):
            if current.ready() and current.accepting(): break
            time.sleep(.05)
        side.say("/ferry apply homelab")
        results = side.w.drain()
        ran = [r.check for r in side.runner.requests[runs:]]
        print(f"\n{kind}: first answer {answers[0]} after {took:.1f} s with {waiting} job queued; second {answers[1]}; results {[r.get('ok') for r in results]}; Ansible applies: {ran.count(False)}")
    finally:
        current.release()
