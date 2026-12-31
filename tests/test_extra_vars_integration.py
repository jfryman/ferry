import html
import json
import http.client
import threading

import pytest

from ferry import render
from ferry.service import BoundedHTTPServer, make_handler
from test_extra_vars_service import side
from test_job_page import Watched
from test_restart import Killed, kind
from test_s3_projects import next_owner
from test_s3serve_audit import AuditS3, configure
from test_service import clean_run


def public_jobs(service):
    server = BoundedHTTPServer(('127.0.0.1', 0), make_handler(service))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=10)
    try:
        connection.request('GET', '/jobs')
        response = connection.getresponse()
        assert response.status == 200
        return json.loads(response.read())
    finally:
        connection.close()
        server.stop()
        server.server_close()


def test_s3_takeover_retains_data_and_never_completes_partial_project(side, monkeypatch):
    side.store = AuditS3()
    side.owners = [configure(side.w, side.store)]
    side.svc.settings.job_timeout_minutes = 1
    try:
        side.planned('/ferry plan -e \'{"app_apply_now":false}\'')
        side.say('/ferry apply')
        post = side.svc._post_result
        def die_before_final_result(job, change, body):
            marker = render.trusted_marker(body, side.svc.marker_key())
            if marker and marker[0] == 'apply':
                raise Killed
            return post(job, change, body)
        with monkeypatch.context() as patch:
            patch.setattr(side.svc, '_post_result', die_before_final_result)
            with pytest.raises(Killed):
                side.one()
        requests = list(side.runner.requests)
        next_owner(side)
        assert side.runner.requests == requests
        recovered = [marker[1] for body in side.bodies()
                     if (marker := render.trusted_marker(body, side.svc.marker_key())) and marker[0] == 'apply']
        assert recovered and recovered[-1]['extra_vars'] == {'app_apply_now': False}
        assert side.statuses('ferry/apply: homelab')[-1][0] != 'success'
        assert side.svc.state.jobs()[0]['extra_vars'] == ['app_apply_now']
    finally:
        for persistence in side.owners:
            if not persistence.stop.is_set():
                persistence.release()


def test_variable_apply_uses_existing_named_project_catchup_exclusion(side):
    from test_catchup import plan_with_deferred
    side.planned('/ferry plan -e app_apply_now=true')
    side.runner.queue = [plan_with_deferred()]
    side.say('/ferry apply')
    assert side.one()['ok']
    assert side.svc.state.defer_rows() == []
    assert side.svc.catchup_tick() == []
    assert not (side.svc.state.applied_get('homelab') or {}).get('history')
    assert side.statuses('ferry/apply: homelab')[-1][0] != 'success'
    assert 'schedules no deferred-host catch-up' in side.bodies()[-1]


def test_authenticated_job_and_audit_show_types_but_public_jobs_show_only_names(kind, repo, tmp_path):
    (repo / 'ferry.yaml').write_text('playbooks:\n  - {name: site, path: site.yml, extra_vars: [app_apply_now, app_label]}\n' + (repo / 'ferry.yaml').read_text())
    watched = Watched(kind, repo, tmp_path, runs=[clean_run()])
    try:
        watched.say('/ferry plan -e \'{"app_apply_now":false,"app_label":"<b>literal</b>"}\'')
        page = watched.link()
        status, body = watched.page(page)
        assert status == 200 and '&lt;b&gt;literal&lt;/b&gt;' in body
        assert 'boolean' in html.unescape(body) and '<b>literal</b>' not in body
        assert watched.page(page, headers={})[0] == 401
        assert watched.one()['ok']
        marker = next(marker[1] for body in reversed(watched.bodies())
                      if (marker := render.trusted_marker(body, watched.svc.marker_key())) and marker[0] == 'plan')
        record = json.loads(watched.svc.audit.store.get(marker['audit']['id']).data)
        assert 'app_apply_now (boolean): false' in record['extra_vars']
        assert '"<b>literal</b>"' in record['extra_vars']
        payload = public_jobs(watched.svc)
        assert 'literal' not in json.dumps(payload)
        assert 'app_apply_now' in json.dumps(payload)
    finally:
        watched.close()
