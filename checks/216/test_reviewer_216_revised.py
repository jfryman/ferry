"""Reviewer-only revised-head probes, not part of the PR."""
import pytest
import test_reviewer_216 as result_probes
import test_reviewer_216_supersession as supersession_probes
from test_job_page import BASE, watched  # noqa: F401
from test_restart import Killed
from test_agree import raises
from ferry.state import SQLiteState
from ferry import render

@pytest.fixture(params=['github', 'gitlab'])
def kind(request):
    return request.param

@pytest.mark.parametrize('pages', [False, True], ids=['no_pages', 'pages'])
@pytest.mark.parametrize('case', ['plan', 'apply', 'not_run', 'supersession'])
def test_retained_faults_with_and_without_pages(repo, tmp_path, monkeypatch, kind, watched, pages, case):
    made = []
    def factory(*args, **kw):
        w = watched(pages=pages, **kw)
        made.append(w)
        return w
    monkeypatch.setattr(result_probes, 'Restartable', factory)
    monkeypatch.setattr(supersession_probes, 'Restartable', factory)
    if case in ('plan', 'apply'):
        result_probes.test_posted_result_status_transient_failure_retries(repo, tmp_path, monkeypatch, kind, case)
    elif case == 'not_run':
        result_probes.test_not_run_status_transient_failure_retries(repo, tmp_path, monkeypatch, kind)
    else:
        supersession_probes.test_completed_newer_job_protected_during_old_recovery(repo, tmp_path, monkeypatch, kind)
    [w] = made
    assert not w.svc._unread
    if case == 'supersession':
        assert w.host.says('ferry/plan: homelab') == ('success', 'plan is clean')
    bodies, calls, statuses = w.bodies(), w.comment_calls(), len(w.posted)
    for _ in range(2):
        w.svc.recover_acks()
        w.restart()
        assert w.bodies() == bodies and w.comment_calls() == calls and len(w.posted) == statuses
    markers = [m for c in w.said if (m := render.trusted_marker(c['body'], w.svc.marker_key()))]
    _, marker = markers[-1]
    name = f"ferry/{'apply' if case == 'not_run' else marker['action'] if 'action' in marker else markers[-1][0]}: homelab"
    if pages:
        rid = (marker.get('audit') or {}).get('id')
        assert rid and w.host.held[name]['target_url'] == f'{BASE}/runs/{rid}'
    else:
        assert w.host.held[name]['target_url'] is None


def test_reused_job_number_does_not_adopt_old_finished_page(watched, monkeypatch, tmp_path):
    w = watched()
    # Old state file had jobs 1 and 2, both with stored pages and records.
    for _ in range(2):
        w.say('/ferry plan')
        old_page = w.link()
        assert w.one()['ok']
    old_record = w.marker()[1]['audit']['id']
    # A replacement operational state file restarts job numbering; audit history survives.
    # No files are deleted and the persistent audit database is unchanged.
    w.db = tmp_path / 'replacement-state.db'
    w.svc.state = SQLiteState(w.db)
    w.svc.state.saw_head(1, w.w.sha, w.svc.clock() - 120)
    later = w.svc.clock() + 100
    w.svc.clock = lambda: later
    monkeypatch.setattr(type(w.svc.live), 'open_job', raises(OSError('page creation unavailable')))
    w.say('/ferry plan')  # new job 1 has no page
    w.killed_at(monkeypatch, w.runner, 'run')
    w.restart(recover=False)
    w.svc._inventories = ('homelab',)
    w.say('/ferry plan')  # new job 2 also has no page; result is still audited
    original = w.runner.run
    def run(req):
        result = original(req)
        w.host.down['POST'] = 502
        return result
    with monkeypatch.context() as m:
        m.setattr(w.runner, 'run', run)
        assert w.one()['ok']
    new_record = w.marker()[1]['audit']['id']
    assert new_record != old_record and w.rows == ['running', 'ok']
    w.host.down.clear()
    w.svc.recover_acks()
    actual = w.host.held['ferry/plan: homelab']['target_url']
    print('PAGE_IDENTITY', w.gitlab, 'old_page', old_page, 'old_record', old_record, 'new_record', new_record, 'actual', actual)
    assert actual not in (f'{BASE}/runs/{old_record}', f'{BASE}/runs/job/{old_page}')


def test_control_strict_page_identity_does_not_adopt_old_record(watched, monkeypatch, tmp_path):
    from ferry.service import Service
    real = Service._find_page
    def strict(self, job, finished=False):
        return real(self, job, finished=False)
    monkeypatch.setattr(Service, '_find_page', strict)
    test_reused_job_number_does_not_adopt_old_finished_page(watched, monkeypatch, tmp_path)
