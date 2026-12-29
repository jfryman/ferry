"""Keep the material recovery limits visible in the operator runbook."""
from pathlib import Path


def test_runbook_names_recovery_limits_without_claiming_remote_quiet():
    text = (Path(__file__).resolve().parents[1] / "docs/operations.md").read_text().lower()
    for phrase in ["without an executor", "job limit", "downgrading", "0.18.2",
                   "lost connection mid-task", "timeout:", "async", "open decision"]:
        assert phrase in text
    assert "does not prove the hosts are quiet" in text


def test_operator_finish_docs_match_completion_contract():
    text = (Path(__file__).resolve().parents[1] / "docs/run.md").read_text()
    text = " ".join(text.split())
    assert "`ended` (boolean)" in text
    assert "only with `ended=true`" in text
    assert "legacy failed finish without `ended`" in text
    assert "does not itself create a block" not in text
