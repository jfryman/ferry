"""Named playbook projects and legacy single-playbook configuration."""

import pytest
import yaml

from ferry import config


def load(tmp_path, **values):
    path = tmp_path / "ferry.yaml"
    path.write_text(yaml.safe_dump(values))
    return config.load(path)


def test_legacy_default_and_explicit_selection(tmp_path):
    cfg = load(tmp_path, playbook="main.yml")
    assert cfg.playbook == "main.yml"
    assert cfg.select_playbook(None) is None
    assert cfg.select_playbook("main.yml") is None
    assert cfg.playbook_path(None) == "main.yml"
    assert cfg.projects() == [config.PlaybookConfig(None, "main.yml")]
    assert cfg.projects("default") == cfg.projects()
    with pytest.raises(ValueError, match="isn't in"):
        cfg.select_playbook("other")


def test_named_projects_replace_legacy_default(tmp_path):
    cfg = load(tmp_path, playbooks=[
        {"name": "base", "path": "playbooks/base.yml"},
        {"name": "accounts", "path": "accounts.yaml", "inventory": "default", "autoplan": False},
    ])
    assert cfg.playbook == "playbooks/base.yml"
    assert cfg.select_playbook(None) == "base"
    assert cfg.select_playbook("base") == "base"
    assert cfg.select_playbook("accounts") == "accounts"
    assert cfg.playbook_path(None) == "playbooks/base.yml"
    assert cfg.playbook_path("accounts") == "accounts.yaml"
    assert [p.autoplan for p in cfg.projects()] == [True, False]
    for selection in ("site.yml", "accounts.yaml", "unknown", "", 7):
        with pytest.raises(ValueError, match="isn't in"):
            cfg.select_playbook(selection)


def test_projects_filter_inventory_without_filtering_autoplan(tmp_path):
    cfg = load(tmp_path,
        inventories=[{"name": "east", "path": "inventories/east"}, {"name": "west", "path": "inventories/west"}],
        playbooks=[{"name": "shared", "path": "shared.yml"},
                   {"name": "east", "path": "east.yml", "inventory": "east", "autoplan": False},
                   {"name": "west", "path": "west.yml", "inventory": "west"}])
    assert [p.name for p in cfg.projects("east")] == ["shared", "east"]
    assert [p.name for p in cfg.projects("west")] == ["shared", "west"]
    assert len(cfg.projects()) == 3


@pytest.mark.parametrize("projects", [
    [], "site.yml", ["site.yml"], [7], [{}], [{"name": "base"}],
    [{"path": "site.yml"}], [{"name": "-base", "path": "site.yml"}],
    [{"name": "bad name", "path": "site.yml"}], [{"name": "a/b", "path": "site.yml"}],
    [{"name": "base", "path": "../site.yml"}], [{"name": "base", "path": "/site.yml"}],
    [{"name": "base", "path": "./site.yml"}], [{"name": "base", "path": "a/../site.yml"}],
    [{"name": "base", "path": "-site.yml"}], [{"name": "base", "path": "{{ x }}.yml"}],
    [{"name": "base", "path": "site.yml", "autoplan": "false"}],
    [{"name": "base", "path": "site.yml", "autoplan": 1}],
    [{"name": "base", "path": "site.yml", "inventory": "missing"}],
    [{"name": "base", "path": "site.yml", "inventory": ["default"]}],
    [{"name": "base", "path": "site.yml", "unknown": True}],
    [{"name": "base", "path": "site.yml"}, {"name": "base", "path": "other.yml"}],
])
def test_invalid_project_configuration_is_refused(tmp_path, projects):
    with pytest.raises(ValueError, match="playbooks"):
        load(tmp_path, playbooks=projects)


def test_cannot_mix_legacy_and_named_configuration(tmp_path):
    with pytest.raises(ValueError, match="not both"):
        load(tmp_path, playbook="site.yml", playbooks=[{"name": "base", "path": "base.yml"}])


def test_each_project_field_changes_digest(tmp_path):
    original = {"name": "base", "path": "base.yml", "autoplan": True}
    before = load(tmp_path, playbooks=[original]).digest()
    for field, value in (("name", "renamed"), ("path", "other.yml"), ("inventory", "default"), ("autoplan", False)):
        assert load(tmp_path, playbooks=[{**original, field: value}]).digest() != before


def test_method_names_are_not_configuration_keys(tmp_path):
    with pytest.raises(ValueError, match="unknown key"):
        load(tmp_path, projects=[])


@pytest.mark.parametrize('values,expected', [({}, '383648bf3eede255'),
                                           ({'playbook': 'main.yml'}, '707d75cbaa487513')])
def test_legacy_digest_matches_0182_code(tmp_path, values, expected):
    # Computed by 0.18.2's config.load(...).digest() for these exact configurations.
    assert load(tmp_path, **values).digest() == expected
