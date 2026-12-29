"""Copies of #204 AuditStore method/row contracts; no merge of main required."""
import sqlite3

import pytest

from ferry.audit import new_run_id
from ferry.s3audit import S3Audit
from ferry.s3state import Away


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "state.db"
    saved = []
    store = S3Audit(None, lambda: saved.append(True), lambda: 1000).bind(database=path, key=b"key")
    return store, path, saved


def page(number=1, opened=1):
    # #204 keeps one JSON document, rather than normalizing page internals.
    return dict(job=number, opened=opened, ended=None, action="apply", phase="waiting",
                reason="", note=S3Audit.OUTPUT_NOTICE, invs=[dict(name="lab", run=None, phase="waiting")])


def test_job_page_contract_and_takeover_closure(setup):
    store, path, saved = setup
    pid = new_run_id()
    original = page()
    store.live_job_begin(pid, original)
    assert len(saved) == 1
    assert store.live_job_get(pid) == original
    assert store.live_jobs_of(1) == [(pid, original)]
    assert store.live_jobs_unended() == [dict(id=pid, state=original)]
    second = S3Audit(None, lambda: saved.append(True), lambda: 2000).bind(database=path, key=b"key")
    restored = second.live_job_get(pid)
    restored.update(ended=2000, reason="ferry ended while it ran", phase="ended")
    second.live_job_save(pid, restored)
    assert second.live_job_get(pid) == restored
    assert second.live_jobs_unended() == []
    assert len(saved) == 2


def test_all_open_pages_and_newest_500_ended_pages_survive(setup):
    store, path, saved = setup
    oldest = None
    for number in range(510):
        pid = new_run_id()
        oldest = oldest or pid
        state = page(number, number)
        store.live_job_begin(pid, state)
        store.live_job_save(pid, dict(state, ended=number + 1))
    open_ids = []
    for number in range(205):
        pid = new_run_id()
        store.live_job_begin(pid, page(1000 + number))
        open_ids.append(pid)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM live_jobs WHERE ended IS NOT NULL").fetchone() == (500,)
    assert store.live_job_get(oldest) is None
    assert {row["id"] for row in store.live_jobs_unended()} == set(open_ids)


def test_job_page_persist_failure_is_not_confirmed(setup):
    store, path, saved = setup
    def fail():
        raise Away()
    store.persist = fail
    with pytest.raises(Away):
        store.live_job_begin(new_run_id(), page())


def test_live_metadata_survives_but_output_is_process_local(setup):
    store, path, saved = setup
    rid = new_run_id()
    store.live_begin(rid, repo="o/r", change=1, action="apply", inventory="lab", scope="all", started=1,
                     meta=dict(job=3))
    store.live_append(rid, [(1, "private local stream")])
    assert store.live_events(rid) == [(1, "private local stream")]
    second = S3Audit(None, lambda: None, lambda: 1000).bind(database=path, key=b"key")
    assert second.live_events(rid) == []
    assert second.live_get(rid)["meta"]["job"] == 3
    assert "lost with the node" in second.live_get(rid)["meta"]["output_notice"]
    second.live_end(rid, 2, "sealed")
    assert second.live_unended() == []
    assert second.live_history("apply", "lab", "all")[0]["ended"] == 2


def test_job_reads_require_bind_and_invalid_ids_match_existing_shape():
    store = S3Audit(None, lambda: None, lambda: 0)
    for call in (lambda: store.live_job_get("bad"), lambda: store.live_jobs_of(1), store.live_jobs_unended):
        with pytest.raises(RuntimeError):
            call()


def test_sealed_page_displays_output_loss_notice():
    from ferry.audit import Stored, canonical, digest, render_run
    rid = new_run_id()
    body = canonical(dict(id=rid, result={}, hosts={}))
    stored = Stored(rid, body, digest(body), "", True, None)
    html = render_run(stored, live=dict(started=1, ended=2, meta=dict(output_notice=S3Audit.OUTPUT_NOTICE)))
    assert S3Audit.OUTPUT_NOTICE in html


def test_retry_job_page_begin_after_failed_save(setup):
    store, path, saved = setup
    pid = new_run_id()
    def fail():
        raise Away()
    store.persist = fail
    with pytest.raises(Away):
        store.live_job_begin(pid, page())
    store.persist = lambda: saved.append(True)
    # The page layer retries persistence via save, retaining the same page id.
    store.live_job_save(pid, page())
    assert len(saved) == 1
    assert store.live_job_get(pid)["job"] == 1


def test_completed_stream_replay_expires_with_metadata_but_open_stream_survives(setup):
    store, path, saved = setup
    open_id = new_run_id()
    store.live_begin(open_id, repo="o/r", change=1, action="apply", inventory="lab", scope="all", started=1)
    store.live_append(open_id, [(1, "open")])
    first = last = None
    for number in range(501):
        rid = new_run_id()
        first = first or rid
        last = rid
        store.live_begin(rid, repo="o/r", change=1, action="apply", inventory="lab", scope="all", started=1)
        store.live_append(rid, [(1, "completed")])
        store.live_end(rid, number + 2, "sealed")
    assert store.live_get(first) is None
    assert store.live_events(first) == []
    assert store.live_events(last) == [(1, "completed")]
    assert store.live_events(open_id) == [(1, "open")]
    assert len(store._events) == 501
