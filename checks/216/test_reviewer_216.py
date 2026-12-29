"""Reviewer-only probes; not part of the PR."""
import pytest
from test_restart import Restartable, Killed
from test_service import clean_run, failed_run

@pytest.mark.parametrize('kind', ['github', 'gitlab'])
@pytest.mark.parametrize('action', ['plan', 'apply'])
def test_posted_result_status_transient_failure_retries(repo, tmp_path, monkeypatch, kind, action):
    w = Restartable(kind, repo, tmp_path)
    if action == 'apply':
        w.planned()
    w.say('/ferry ' + action)
    w.killed_at(monkeypatch, w.svc, '_' + action + '_status')
    name = f'ferry/{action}: homelab'
    assert w.host.says(name)[1] == 'running'
    before = w.bodies()
    w.host.down['POST'] = 502
    w.restart()
    observed = (w.rows, w.host.says(name), w.svc._unread)
    w.host.down.clear()
    w.svc.recover_acks()
    print('RECOVERY', kind, action, observed, 'AFTER', w.rows, w.host.says(name))
    assert w.bodies() == before
    assert w.host.says(name)[0] == 'success'

@pytest.mark.parametrize('kind', ['github', 'gitlab'])
def test_not_run_status_transient_failure_retries(repo, tmp_path, monkeypatch, kind):
    w = Restartable(kind, repo, tmp_path, two=True, runs=[clean_run(), clean_run(), failed_run()])
    w.planned()
    w.svc._inventories = ('homelab', 'prod')
    w.say('/ferry apply')
    # Final result marker includes prod in not_run, but neither its status nor comment was posted.
    w.killed_at(monkeypatch, w.svc, '_apply_status')
    assert w.marker()[1]['not_run'] == ['prod']
    w.host.down['POST'] = 502
    w.restart()
    before = w.bodies()
    observed = (w.rows, w.host.says('ferry/apply: prod'), w.svc._unread)
    w.host.down.clear()
    w.svc.recover_acks()
    print('NOTRUN', kind, observed, 'AFTER', w.rows, w.host.says('ferry/apply: prod'))
    assert w.bodies() == before
    assert w.host.says('ferry/apply: prod')[0] == ('canceled' if kind == 'gitlab' else 'failure')
