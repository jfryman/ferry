import pytest

from ferry import cli, run_selectors


@pytest.mark.parametrize(('selector', 'subject_matches', 'group_matches'), [
    ('sub:shared', True, False),
    ('group:shared', False, True),
    ('shared', True, True),
])
def test_inventory_separates_equal_subject_and_group_names(selector, subject_matches, group_matches):
    assert run_selectors.matches([selector], {'sub': 'shared', 'groups': []}) is subject_matches
    assert run_selectors.matches([selector], {'sub': 'other', 'groups': ['shared']}) is group_matches


def test_env_keeps_each_selector_in_its_claim_namespace(monkeypatch):
    monkeypatch.setenv('FERRY_RUN_ALLOWED_SUBJECTS', 'sub:shared, plain')
    monkeypatch.setenv('FERRY_RUN_ALLOWED_GROUPS', 'group:shared')
    assert cli._run_allowed_env('SUBJECTS', 'sub') == ('shared', 'plain')
    assert cli._run_allowed_env('GROUPS', 'group') == ('shared',)
    monkeypatch.setenv('FERRY_RUN_ALLOWED_GROUPS', 'sub:shared')
    with pytest.raises(SystemExit, match='must use group:'):
        cli._run_allowed_env('GROUPS', 'group')


def test_legacy_warns_without_disclosing_identity(caplog):
    run_selectors._warn_legacy.cache_clear()
    run_selectors.validate(['old-example'], 'example config')
    assert run_selectors.env_entries('old-example', 'FERRY_RUN_ALLOWED_SUBJECTS', 'sub') == ('old-example',)
    assert 'apply.run_allowed' in caplog.text and 'FERRY_RUN_ALLOWED_SUBJECTS' in caplog.text
    assert 'deprecated' in caplog.text and 'old-example' not in caplog.text


@pytest.mark.parametrize('value', ['sub:', 'group: '])
def test_empty_typed_selector_is_refused(value):
    with pytest.raises(ValueError, match='empty run selector'):
        run_selectors.validate([value], 'example config')
