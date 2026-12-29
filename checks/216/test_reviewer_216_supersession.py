"""Reviewer-only supersession fault probe."""
import pytest
from test_restart import Restartable
from test_agree import raises

@pytest.mark.parametrize('kind', ['github', 'gitlab'])
def test_completed_newer_job_protected_during_old_recovery(repo, tmp_path, monkeypatch, kind):
    w = Restartable(kind, repo, tmp_path)
    w.say('/ferry plan')
    w.killed_at(monkeypatch, w.runner, 'run')
    with monkeypatch.context() as m:
        m.setattr(w.svc.vcs, 'list_notes', raises(ConnectionError('down')))
        w.restart()
    w.svc._inventories = ('homelab',)
    w.say('/ferry plan')
    original = w.runner.run
    def run(req):
        result = original(req)
        w.host.down['POST'] = 502  # final status fails, while the signed result comment succeeds
        return result
    with monkeypatch.context() as m:
        m.setattr(w.runner, 'run', run)
        assert w.one()['ok']
    assert w.rows == ['running', 'ok']
    name = 'ferry/plan: homelab'
    assert w.host.says(name)[1] == 'running'
    before = len(w.posted)
    w.host.down.clear()
    w.svc.recover_acks()
    print('SUPERSESSION', kind, 'newer signed result clean:', w.marker()[1]['clean'],
          'rows:', w.rows, 'status:', w.host.says(name), 'posts:', w.posted[before:])
    assert w.host.says(name)[1] != 'ferry restarted while this ran'

@pytest.mark.parametrize('kind', ['github', 'gitlab'])
def test_baseline_without_added_cleanup_does_not_overwrite(repo, tmp_path, monkeypatch, kind):
    from ferry.service import Service
    monkeypatch.setattr(Service, '_end_statuses', lambda *a, **kw: None)
    test_completed_newer_job_protected_during_old_recovery(repo, tmp_path, monkeypatch, kind)
