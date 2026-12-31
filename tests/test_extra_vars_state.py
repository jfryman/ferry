import json

import pytest

from ferry.state import MemoryState, SQLiteState
from test_s3serve import initialized, owner
from test_s3state import FakeS3


@pytest.mark.parametrize('disk', [False, True])
def test_private_values_survive_queue_but_only_allowed_names_are_public(tmp_path, disk):
    state = SQLiteState(tmp_path / 'state.db') if disk else MemoryState()
    values = {'app_apply_now': {'enabled': False, 'note': '<untrusted>@example'}}
    job = state.open_job({'action': 'plan', 'started': 1, 'extra_vars': values, 'playbook': 'site'})
    if disk:
        state = SQLiteState(tmp_path / 'state.db')
    queued = state.unfinished_jobs()[0]
    assert queued['extra_vars'] == values and queued['playbook'] == 'site'
    state.update_job(job, {'result': 'refused'})
    assert 'extra_vars' not in state.jobs()[0]  # not yet checked against the trusted list
    state.update_job(job, {'extra_vars_names': ['app_apply_now'], 'result': 'ok'})
    public = state.jobs()[0]
    assert public['extra_vars'] == ['app_apply_now']
    assert 'extra_vars_names' not in public and '<untrusted>' not in json.dumps(public)
    plain = state.record_job({'action': 'plan', 'started': 2, 'result': 'ok'})
    assert 'extra_vars' not in state.jobs()[0]


def test_extra_vars_survive_confirmed_s3_snapshot_not_local_copy():
    store = FakeS3()
    initialized(store)
    first = owner(store)
    assert first.claim()
    first.state.initialize()
    values = {'app_apply_now': [False, 7, 'text']}
    job = first.state.open_job({'action': 'plan', 'started': 1, 'extra_vars': values, 'playbook': 'site'})
    first.state.update_job(job, {'extra_vars_names': ['app_apply_now']})
    first.release()
    second = owner(store)
    try:
        assert second.claim()
        queued = second.state.unfinished_jobs()[0]
        assert queued['extra_vars'] == values and queued['playbook'] == 'site'
        second.state.update_job(job, {'result': 'ok'})
        assert second.state.jobs()[0]['extra_vars'] == ['app_apply_now']
        assert 'text' not in json.dumps(second.state.jobs())
    finally:
        second.release()
