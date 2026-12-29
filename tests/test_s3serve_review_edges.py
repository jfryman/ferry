"""Review regressions: durable intake deduplication and same-job status phases."""
import pytest
import json
from test_service import sign
from test_gitlab_service import SECRET
from test_restart import Restartable as Side
from test_s3serve_audit import AuditS3, configure
from test_stop import until

@pytest.mark.parametrize('handoff', [False, True])
@pytest.mark.parametrize('host',['github','gitlab'])
def test_postenqueue_save_failure_retains_keys_and_dispatches_identical_apply_once(repo,tmp_path,monkeypatch,host,handoff):
    side=Side(host,repo,tmp_path)
    w=side.w
    store=AuditS3()
    current=configure(w,store)
    successor=None
    w.svc.settings.commit_status=True
    w.svc._inventories=("homelab",)
    w.svc.settings.job_timeout_minutes=1
    side.planned("/ferry plan homelab")
    before_dispatch=len(w.runner.requests)
    original=w.svc._confirm_pages
    fail=[True]
    def fail_after_enqueue():
        if getattr(w.svc._intake,'queued',False) and fail[0]:
            fail[0]=False
            store.away=True
        return original()
    monkeypatch.setattr(w.svc,'_confirm_pages',fail_after_enqueue)
    event='issue_comment' if host=='github' else 'Note Hook'
    payload=w.comment_event('/ferry apply homelab') if host=='github' else w.note_event('/ferry apply homelab')
    body=json.dumps(payload).encode()
    headers=({'X-GitHub-Event':event,'X-GitHub-Delivery':'same-delivery','X-Hub-Signature-256':sign(body)} if host=='github' else {'X-Gitlab-Event':event,'X-Gitlab-Event-UUID':'same-delivery','X-Gitlab-Token':SECRET.decode()})
    def deliver(): return w.svc.receive(headers,body)
    try:
        assert deliver()[0]==202
        assert w.svc.jobs.qsize()==1
        store.away=False
        current.persist()
        current.remote.renew()
        assert until(current.ready,seconds=4)
        if handoff:
            from test_s3serve import owner
            current.release()
            successor=owner(store)
            assert successor.claim()
            old=w.svc
            side.svc=w.svc=type(old)(settings=old.settings, vcs=old.vcs,
                locks=successor.locks, workspace=old.workspace, secret=old.secret,
                runner_factory=old.runner_factory, clock=old.clock, state=successor.state)
            w.svc.standby=False
            w.svc.recover_acks()
        status,answer=deliver()
        assert status==200 and answer == 'duplicate delivery', (status,answer)
        assert w.svc.jobs.qsize() == (0 if handoff else 1)
        results=w.drain()
        assert not results if handoff else len(results)==1 and results[0]['ok']
        applies=[request for request in w.runner.requests[before_dispatch:] if not request.check]
        assert len(applies) == (0 if handoff else 1), applies
    finally:
        store.away=False
        if successor is not None:
            successor.release()
        if not current.stop.is_set():
            current.release()


from test_restart import Restartable

@pytest.mark.parametrize('host',['github','gitlab'])
def test_delayed_queued_status_cannot_overwrite_same_jobs_terminal_result(repo,tmp_path,monkeypatch,host):
    side=Restartable(host,repo,tmp_path,two=True)
    original=side.svc._queued_statuses
    completed=[]
    def pause_before_queued(job):
        # Deterministic interleaving: producer yielded after jobs.put_nowait,
        # before posting queued statuses. Worker completes that same job.
        completed.extend(side.w.drain())
        original(job)
    monkeypatch.setattr(side.svc,'_queued_statuses',pause_before_queued)
    side.say('/ferry plan homelab')
    assert completed and completed[0]['ok'], completed
    statuses=side.statuses('ferry/plan: homelab')
    assert statuses[-1][0]=='success', statuses
    assert not side.svc.state.unfinished_jobs()
    before=list(statuses)
    side.svc.recover_acks()
    assert side.statuses('ferry/plan: homelab')==before
