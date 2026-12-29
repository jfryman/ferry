"""Recovery across both sides of the ending snapshot and partial code-host publication."""
import json
from types import SimpleNamespace
import pytest
from ferry import render
from ferry.audit import new_run_id
from test_s3serve_audit import AuditS3, configure
from test_service import World


def setup(world, p, inventory='homelab'):
    jid = p.state.open_job(dict(action='apply', pr=1, sha=world.sha, user='james', inventory=inventory,
                               started=world.svc.clock()-10))
    p.state.update_job(jid, {'result':'running', 'apply_tracked':True})
    return jid


def completion(w, p, jid, inv='homelab', kind='running', deferred=None):
    row=dict(run_id='dispatch-'+inv, job=jid, inventory=inv, sha=w.sha, pr=1, hosts=[],
             started=w.svc.clock()-9, deadline=w.svc.clock()+100, audit_id=new_run_id())
    value={**row, 'ok':True, 'ended':True, 'killed_at_limit':False,
           'at':w.svc.clock()-1, 'deferred':deferred or {}}
    value['marker']=render.marker('apply', value, w.svc.marker_key())
    p.remote.write_run(row['run_id'], json.dumps(value).encode())
    p.state.safety_put(kind, row['run_id'], row if kind=='running' else {**value, 'marker':None})
    return value


def test_single_running_compact_recovers_job(repo,tmp_path):
    w=World(repo,tmp_path/'world'); p=configure(w,AuditS3())
    try:
        jid=setup(w,p); completion(w,p,jid)
        w.svc.recover_acks()
        assert p.state.jobs()[0]['result']=='ok'
        assert not w.svc._unread
    finally: p.release()


def test_post_snapshot_completion_tracks_deferred_before_publication(repo,tmp_path,monkeypatch):
    w=World(repo,tmp_path/'world'); p=configure(w,AuditS3())
    observed=[]
    original=w.svc.vcs.post_note
    def post(pr,body):
        if 'Recovered apply result' in body:
            observed.append((p.state.defer_rows('homelab'), p.state.applied_get('homelab')))
        return original(pr,body)
    monkeypatch.setattr(w.svc.vcs,'post_note',post)
    try:
        jid=setup(w,p); completion(w,p,jid,kind='result',deferred={'busy-host':{'reasons':['busy']}})
        w.svc.recover_acks()
        assert p.state.jobs()[0]['result']=='ok'
        assert observed and observed[0][0], ('published before deferred facts',observed)
        assert p.state.defer_rows('homelab'), 'deferred host permanently lost after recovery closes job'
    finally: p.release()


def test_partial_existing_results_and_last_compact_close_job(repo,tmp_path,monkeypatch):
    w=World(repo,tmp_path/'world'); p=configure(w,AuditS3())
    try:
        jid=setup(w,p,inventory=None)
        a=completion(w,p,jid,'homelab')
        w.svc.vcs.post_note(1,render.marker('apply',{k:v for k,v in a.items() if k!='marker'},w.svc.marker_key()))
        completion(w,p,jid,'second')
        monkeypatch.setattr(w.svc,'_default_config',lambda: SimpleNamespace(inventories=[SimpleNamespace(name='homelab'),SimpleNamespace(name='second')]))
        w.svc.recover_acks()
        assert not w.svc._unread
        assert p.state.jobs()[0]['result']=='ok', p.state.jobs()[0]
    finally: p.release()


def test_transient_compact_read_does_not_finalize_unknown_job(repo,tmp_path,monkeypatch):
    from ferry.s3state import Away
    w=World(repo,tmp_path/'world'); p=configure(w,AuditS3())
    try:
        jid=setup(w,p); completion(w,p,jid,kind='result')
        original=p.remote.read_run
        def away(*args): raise Away()
        monkeypatch.setattr(p.remote,'read_run',away)
        w.svc.recover_acks()
        assert p.state.unfinished_jobs(), ('job irreversibly closed on transient read',p.state.jobs())
        assert jid in w.svc._unread
        monkeypatch.setattr(p.remote,'read_run',original)
        w.svc.recover_acks()
        assert p.state.jobs()[0]['result']=='ok'
    finally: p.release()


def test_late_nullable_job_deferred_followup_and_plan_invalidation(repo,tmp_path):
    from test_s3audit import record
    w=World(repo,tmp_path/'world'); p=configure(w,AuditS3())
    try:
        rid=new_run_id()
        row=dict(run_id='late-catchup', audit_id=rid, job=None,inventory='homelab',sha=w.sha,pr=1,
                 hosts=[],started=w.svc.clock()-10, deadline=1)
        w.svc.inventory_blocks.put(row,'ferry ended while it ran')
        value=record(); value.update(id=rid,execution={k:row[k] for k in ('run_id','job','inventory','sha')},
            result={'clean':True,'ended':True},deferred={'busy-host':{'reasons':['busy']}},at=w.svc.clock()-1)
        assert w.svc.audit.put(value).stored
        w.svc.inventory_blocks.reconcile()
        [host]=p.state.defer_rows('homelab')
        w.svc._followup(host,'covered',['busy-host'],w.sha,mr_note=False)
        assert any(f['outcome']=='covered' for f in w.svc.audit.store.followups(rid))
        assert w.svc.inventory_blocks.plan_refusal(1,'homelab',{'at':row['started']-1})
        assert not p.state.blocks()
    finally: p.release()
