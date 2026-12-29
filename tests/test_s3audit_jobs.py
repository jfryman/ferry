"""Copies of #204 AuditStore method/row contracts; no merge of main required."""
import shutil
import sqlite3
import stat
import threading

import pytest

from ferry.audit import new_run_id
from ferry.s3audit import S3Audit
from ferry.s3state import Away


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "state.db"
    saved = []
    path.touch(mode=0o600)
    store = S3Audit(None, lambda: saved.append(True), lambda: 1000).bind(database=path, key=b"key")
    return store, path, saved


def page(number=1, opened=1):
    # #204 keeps one JSON document, rather than normalizing page internals.
    return dict(job=number, opened=opened, ended=None, action="apply", phase="waiting",
                reason="", note="", invs=[dict(name="lab", run=None, phase="waiting")])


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


def test_page_updates_mark_dirty_without_synchronous_save(setup):
    store, path, saved = setup
    deferred = []
    def fail():
        raise AssertionError("page operation attempted a real save")
    store.persist = fail
    store.persist_later = lambda: deferred.append(True)
    pid, rid = new_run_id(), new_run_id()
    store.live_job_begin(pid, page())
    store.live_job_save(pid, dict(page(), ended=2))
    store.live_begin(rid, repo="o/r", change=1, action="apply", inventory="lab", scope="all", started=1)
    store.live_end(rid, 2, "sealed")
    assert deferred == [True] * 4
    assert saved == []
    assert store.live_job_get(pid)["ended"] == 2


def test_live_metadata_survives_but_output_is_node_local(setup, tmp_path):
    store, path, saved = setup
    rid = new_run_id()
    store.live_begin(rid, repo="o/r", change=1, action="apply", inventory="lab", scope="all", started=1,
                     meta=dict(job=3))
    store.live_append(rid, [(1, "private local stream")])
    assert store.live_events(rid) == [(1, "private local stream")]
    assert "output_notice" not in store.live_get(rid)["meta"]
    target = tmp_path / "restored" / "state.db"
    target.parent.mkdir()
    shutil.copyfile(path, target)
    second = S3Audit(None, lambda: None, lambda: 1000).bind(database=target, key=b"key")
    assert second.live_events(rid) == []
    assert second.live_get(rid)["meta"]["job"] == 3
    assert S3Audit.OUTPUT_NOTICE == second.live_get(rid)["meta"]["output_notice"]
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
    assert S3Audit.OUTPUT_NOTICE in __import__("html").unescape(html)


def test_broken_notification_does_not_fail_page_mutation(setup, caplog):
    store, path, saved = setup
    pid = new_run_id()
    def fail():
        raise Away()
    store.persist_later = fail
    store.live_job_begin(pid, page())
    assert store.live_job_get(pid) == page()
    assert "persistence notification failed" in caplog.text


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
    with sqlite3.connect(store._local_database) as db:
        assert db.execute("SELECT COUNT(DISTINCT run_id) FROM live_events").fetchone() == (501,)
    assert not hasattr(store, "_events")



def test_local_stream_file_mode_schema_and_update_trigger(setup):
    store, path, saved = setup
    rid = new_run_id()
    assert store._local_database.parent == path.parent
    assert stat.S_IMODE(store._local_database.stat().st_mode) == stat.S_IMODE(path.stat().st_mode)
    store.live_append(rid, [(1, "local")])
    with sqlite3.connect(store._local_database) as local:
        columns = [row[1] for row in local.execute("PRAGMA table_info(live_events)")]
        assert columns == ["run_id", "seq", "body"]
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            local.execute("UPDATE live_events SET body='changed'")
        local.execute("DELETE FROM live_events WHERE run_id=?", (rid,))
        local.commit()
    with sqlite3.connect(path) as shared:
        assert shared.execute("SELECT name FROM sqlite_master WHERE name='live_events'").fetchone() is None
    assert store.live_events(rid) == []


def test_healthy_pages_have_no_loss_notice_and_sealed_log_suppresses_it(setup):
    from ferry.audit import Stored, canonical, digest, render_run
    store, path, saved = setup
    pid, rid = new_run_id(), new_run_id()
    store.live_job_begin(pid, page())
    assert store.live_job_get(pid)["note"] == ""
    store.live_begin(rid, repo="o/r", change=1, action="apply", inventory="lab", scope="all", started=1)
    assert "output_notice" not in store.live_get(rid)["meta"]
    store.live_end(rid, 2, "sealed")
    assert "output_notice" not in store.live_get(rid)["meta"]
    body = canonical(dict(id=rid, result={}, hosts={}, log="Ansible completed"))
    stored = Stored(rid, body, digest(body), "", True, None)
    html = render_run(stored, live=dict(started=1, ended=2, meta=dict(output_notice=S3Audit.OUTPUT_NOTICE)))
    assert S3Audit.OUTPUT_NOTICE not in html


def test_hanging_save_does_not_block_page_read_or_another_job_claim(setup):
    from ferry.audit import new_run_id
    from ferry.state import SQLiteState
    store, path, saved = setup
    state = SQLiteState(path)
    pid = new_run_id()
    store.live_job_begin(pid, page())
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    persistence_mutex = threading.Lock()
    failures, results = [], []
    def hang():
        with persistence_mutex, state._claim_mutex:
            entered.set()
            if not release.wait(10):
                raise TimeoutError("test did not release blocked save")
    store.persist = hang
    class Remote:
        def read_run(self, rid):
            return None
        def write_run(self, rid, body):
            pass
    store.state = Remote()
    def put():
        try:
            store.put(dict(id=new_run_id(), result={}))
        except BaseException as error:
            failures.append(error)
    def read_and_claim():
        try:
            assert store.live_job_get(pid) == page()
            results.append(state.first_sight(["another-job-delivery"], 1000))
            store.live_job_save(pid, page())
            completed.set()
        except BaseException as error:
            failures.append(error)
    store.persist_later = lambda: None
    writer = threading.Thread(target=put)
    reader = threading.Thread(target=read_and_claim)
    writer.start()
    try:
        assert entered.wait(2), "save never entered"
        reader.start()
        assert completed.wait(2), "page read or independent job claim waited for S3"
        assert results == [True]
    finally:
        release.set()
        writer.join(3)
        if reader.ident is not None:
            reader.join(3)
    assert not writer.is_alive() and not reader.is_alive()
    assert failures == []


def test_concurrent_begin_is_not_expired_by_earlier_end(setup):
    store, path, saved = setup
    first, later = new_run_id(), new_run_id()
    store.live_begin(first, repo="o/r", change=1, action="apply", inventory="lab", scope="all", started=1)
    original = store._local_connection
    paused, release = threading.Event(), threading.Event()
    errors = []
    def connection():
        if threading.current_thread().name == "ending":
            paused.set()
            if not release.wait(5):
                raise TimeoutError("cleanup not released")
        return original()
    store._local_connection = connection
    def end():
        try:
            store.live_end(first, 2, "sealed")
        except BaseException as error:
            errors.append(error)
    worker = threading.Thread(target=end, name="ending")
    worker.start()
    try:
        assert paused.wait(2)
        store.live_begin(later, repo="o/r", change=1, action="apply", inventory="lab", scope="all", started=3)
        store.live_append(later, [(1, "healthy output")])
    finally:
        release.set()
        worker.join(3)
    assert not worker.is_alive() and errors == []
    assert store.live_events(later) == [(1, "healthy output")]
    assert "output_notice" not in store.live_get(later)["meta"]


def test_unregistered_local_output_is_deleted_when_metadata_expires(setup):
    store, path, saved = setup
    rid = new_run_id()
    store.live_begin(rid, repo="o/r", change=1, action="apply", inventory="lab", scope="all", started=1)
    with sqlite3.connect(store._local_database) as local:
        local.execute("DELETE FROM local_runs WHERE id=?", (rid,))
        local.commit()
    store.live_append(rid, [(1, "unregistered output")])
    store.live_end(rid, 2, "sealed")
    for number in range(500):
        newer = new_run_id()
        store.live_begin(newer, repo="o/r", change=1, action="apply", inventory="lab", scope="all", started=3)
        store.live_end(newer, number + 3, "sealed")
    assert store.live_get(rid) is None
    assert store.live_events(rid) == []
