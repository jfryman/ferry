import json
from pathlib import Path

import pytest

from ferry import render
from ferry.webhook import classify_command, command_options, parse_note_event
from test_gitlab_service import MR as GL_MR
from test_restart import Restartable, kind
from test_service import R, clean_run, git
from test_shared_plans import QUEUED, SHARED


@pytest.fixture
def side(kind, repo, tmp_path):
    names = '[app_apply_now, app_label]'
    prefix = f'playbooks:\n  - {{name: site, path: site.yml, extra_vars: {names}}}\n'
    (repo / 'ferry.yaml').write_text(prefix + (repo / 'ferry.yaml').read_text())
    result = Restartable(kind, repo, tmp_path, runs=[clean_run() for _ in range(10)])
    original_push = result.push_event
    def push_with_status_endpoint():
        api = result.w.gl if result.gitlab else result.w.gh
        from test_gitlab_service import P as GL_P
        api.routes[('POST', f'{GL_P if result.gitlab else R}/statuses/{result.w.sha}')] = (
            lambda query, data: (result.posted.append(data) or 201, data))
        return original_push()
    result.push_event = push_with_status_endpoint
    return result


def test_repeated_options_have_exact_types_and_escaping():
    kind, match = classify_command('/ferry plan -e app_label="not-a-shell" --extra-vars \'{"app_apply_now":false}\'')
    assert kind == 'bad'  # partial shell quoting is deliberately unsupported
    kind, match = classify_command('/ferry plan -e \'app_label=not a shell\' --extra-vars \'{"app_apply_now":false}\'')
    assert kind == 'run'
    assert command_options(match)['extra-vars'] == ['app_label=not a shell', '{"app_apply_now":false}']
    values = {'app_label': '--><script>@example</script>', 'app_apply_now': False}
    marker = render.marker('plan', {'extra_vars': values}, b'key')
    assert '<script>' not in marker and marker.count('-->') == 1
    assert render.trusted_marker(marker, b'key')[1]['extra_vars'] == values


@pytest.mark.parametrize('tail', ['-e', '-e "unclosed', '-e a=x --tags x --tags y'])
def test_ambiguous_syntax_refused(tail):
    assert classify_command('/ferry plan ' + tail)[0] == 'bad'


def test_queue_equality_includes_data_and_types(side):
    assert side.say('/ferry plan -e app_apply_now=false') == QUEUED
    assert side.say('/ferry plan --extra-vars app_apply_now=false', user=side.second) == SHARED
    assert side.say('/ferry plan -e \'{"app_apply_now":false}\'') == QUEUED
    assert side.say('/ferry plan -e \'{"app_apply_now":0}\'') == QUEUED
    assert [job.extra_vars for job in side.svc.jobs.queue] == [
        {'app_apply_now': 'false'}, {'app_apply_now': False}, {'app_apply_now': 0}]
    assert side.svc.state.unfinished_jobs()[0]['extra_vars'] == {'app_apply_now': 'false'}


@pytest.mark.parametrize('tail', ['-e app_apply_now=true', '--extra-vars \'{"app_apply_now":false}\''])
def test_apply_options_refused_before_queue(side, tail):
    status, reason = side.say('/ferry apply ' + tail)
    assert status == 202 and 'refused' in reason and side.svc.jobs.empty()
    assert 'takes no `--extra-vars`' in side.bodies()[-1]


def test_unallowed_and_duplicate_variables_never_run(side):
    assert side.say('/ferry plan -e unknown_name=anything') == QUEUED
    assert not side.one()['ok'] and side.runner.requests == []
    assert 'extra_vars' not in side.svc.state.jobs()[0]
    status, reason = side.say('/ferry plan -e app_apply_now=a -e app_apply_now=b')
    assert 'refused' in reason and side.svc.jobs.empty()
    assert side.runner.requests == []


def test_empty_automatic_selection_does_not_certify_names(side):
    api = side.w.gl if side.gitlab else side.w.gh
    api.routes[('GET', f'{GL_MR}/diffs' if side.gitlab else f'{R}/pulls/1/files')] = (
        [{'old_path': 'README.md', 'new_path': 'README.md'}] if side.gitlab else [{'filename': 'README.md'}])
    side.say('/ferry plan -e ordinary_unlisted_name=plain')
    assert not side.one()['ok'] and side.runner.requests == []
    assert 'use `/ferry plan -p NAME`' in side.bodies()[-1]
    assert 'extra_vars' not in side.svc.state.jobs()[0]
    side.say('/ferry plan -p site -e ordinary_unlisted_name=plain')
    assert not side.one()['ok'] and side.runner.requests == []
    assert 'not allowed' in side.bodies()[-1]
    assert 'extra_vars' not in side.svc.state.jobs()[0]
    side.say('/ferry plan -p site -e app_apply_now=true')
    assert side.one()['ok']
    assert side.svc.state.jobs()[0]['extra_vars'] == ['app_apply_now']


@pytest.mark.parametrize('named', [False, True])
def test_interrupted_plain_job_retains_selected_playbook(kind, named, repo, tmp_path):
    if named:
        path = repo / 'ferry.yaml'
        path.write_text('playbooks:\n  - {name: site, path: site.yml}\n' + path.read_text())
    plain = Restartable(kind, repo, tmp_path)
    selected = 'site' if named else 'site.yml'
    plain.say('/ferry plan -p ' + selected)
    assert plain.svc.state.unfinished_jobs()[0]['playbook'] == selected
    plain.restart()
    assert '--playbook ' + selected in plain.bodies()[-1]
    assert plain.svc.state.jobs()[0]['playbook'] == selected
    assert plain.runner.requests == []


def test_change_branch_cannot_expand_trusted_allowlist(side):
    path = side.repo / 'ferry.yaml'
    path.write_text(path.read_text().replace('app_label', 'change_only_name'))
    git(side.repo, 'add', 'ferry.yaml')
    assert side.force_push() == QUEUED
    assert side.one()['ok']
    before = len(side.runner.requests)
    assert side.say('/ferry plan -e change_only_name=refused') == QUEUED
    assert not side.one()['ok']
    assert len(side.runner.requests) == before
    assert 'not allowed' in side.bodies()[-1]


def test_legacy_ci_listener_refuses_untrusted_configuration_path():
    payload = {'object_kind': 'note', 'user': {'username': 'writer'},
               'object_attributes': {'noteable_type': 'MergeRequest', 'note': '/ferry plan -e app_apply_now=true'},
               'merge_request': {'iid': 1, 'state': 'opened', 'source_branch': 'feature',
                                 'source_project_id': 1, 'target_project_id': 1}}
    assert parse_note_event(payload, 'ferry') is None


def test_legacy_configuration_refuses_values_before_change_checkout(kind, repo, tmp_path, monkeypatch):
    legacy = Restartable(kind, repo, tmp_path)
    checkouts = []
    checkout = legacy.svc.workspace.pull_request
    def record_checkout(*args):
        checkouts.append(args)
        return checkout(*args)
    monkeypatch.setattr(legacy.svc.workspace, 'pull_request', record_checkout)
    assert legacy.say('/ferry plan -e app_apply_now=true') == QUEUED
    assert not legacy.one()['ok']
    assert checkouts == [] and legacy.runner.requests == []
    assert 'put it on a named project under `playbooks`' in legacy.bodies()[-1]


def test_partial_shell_quoting_is_refused_with_a_comment(side):
    before = len(side.bodies())
    status, reason = side.say("/ferry plan -e msg='two words'")
    assert status == 202 and side.svc.jobs.empty()
    assert len(side.bodies()) == before + 1
    assert "-e 'msg=two words'" in side.bodies()[-1]


def test_exact_replay_legacy_and_named_status_stays_closed_after_restart(side, monkeypatch):
    seen = []
    run = side.runner.run
    def read_values(request):
        seen.append(json.loads(Path(request.extra_vars_file).read_text()) if request.extra_vars_file else None)
        return run(request)
    side.runner.run = read_values
    side.planned('/ferry plan -e \'{"app_apply_now":false}\' -e \'app_label=--><script>literal</script>\'')
    side.say('/ferry apply')
    side.killed_at(monkeypatch, side.svc, '_apply_status' if not side.svc._default_config().playbooks else '_close_ack')
    side.restart()
    assert seen == [{'app_apply_now': False, 'app_label': '--><script>literal</script>'}] * 2
    assert side.statuses('ferry/apply: homelab')[-1][0] != 'success'
    assert side.svc.state.jobs()[0]['extra_vars'] == ['app_apply_now', 'app_label']
    assert '<script>' not in json.dumps(side.svc.state.jobs())
    assert side.say('/ferry plan') == QUEUED and side.one()['ok']
    assert side.statuses('ferry/apply: homelab')[-1][0] != 'success'
    side.say('/ferry apply')
    assert side.one()['ok']
    assert side.statuses('ferry/apply: homelab')[-1][0] == 'success'
    assert seen[-2:] == [None, None]


def test_push_automatic_plan_never_inherits_data_or_clears_apply_debt(side):
    side.planned('/ferry plan -e app_apply_now=true')
    side.say('/ferry apply')
    assert side.one()['ok']
    assert side.force_push() == QUEUED
    assert side.one()['ok']
    assert side.runner.requests[-1].extra_vars_file is None
    assert side.statuses('ferry/apply: homelab')[-1][0] != 'success'


def test_plain_no_host_plan_clears_debt_after_push(side):
    side.planned('/ferry plan -e app_apply_now=true')
    side.say('/ferry apply')
    assert side.one()['ok']
    api = side.w.gl if side.gitlab else side.w.gh
    api.routes[('GET', f'{GL_MR}/diffs' if side.gitlab else f'{R}/pulls/1/files')] = (
        [{'old_path': 'README.md', 'new_path': 'README.md'}] if side.gitlab else [{'filename': 'README.md'}])
    assert side.force_push() == QUEUED
    assert side.one()['ok']
    if side.svc._default_config().playbooks:
        assert side.say('/ferry plan -p site') == QUEUED
        assert side.one()['ok']
    assert side.statuses('ferry/apply: homelab')[-1][0] == 'success'
