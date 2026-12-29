"""Audit durability boundaries: remote bytes, shared index, pending takeover."""
from types import SimpleNamespace
import json
import sqlite3

import pytest

from ferry.audit import AuditExists, canonical, new_run_id, render_run
from ferry.s3audit import S3Audit
from ferry.s3state import Away


class State:
    def __init__(self):
        self.runs, self.notes = {}, {}
        self.away = False
        self.events = []

    def forget_record(self, key):
        pass

    def write_run(self, rid, body):
        self.events.append("remote")
        if self.away:
            raise Away()
        if rid in self.runs:
            assert self.runs[rid].body == body
        self.runs[rid] = SimpleNamespace(body=body, versions=1, delete_marker=False)

    def read_run(self, rid):
        if self.away:
            raise Away()
        return self.runs.get(rid)

    def write_followup(self, rid, identifier, body):
        if self.away:
            raise Away()
        self.notes[rid, identifier] = body

    def read_followups(self, rid):
        if self.away:
            raise Away()
        return [(identifier, body, 1, False) for (run, identifier), body in sorted(self.notes.items()) if run == rid]


@pytest.fixture
def env(tmp_path):
    state = State()
    path = tmp_path / "state.db"
    def persist():
        state.events.append("persist")
    audit = S3Audit(state, persist, lambda: 1000).bind(database=path, key=b"marker")
    return audit, state, path


def record(number=1):
    return dict(id=new_run_id(number), repo="o/r", change=5, action="apply", inventory="lab", sha="abc",
                user="operator", at=number, result={"verdict": "clean"}, rollup="done")


def test_remote_and_index_are_saved_before_success(env):
    audit, state, path = env
    row = record()
    answer = audit.put(row)
    assert answer.stored is True
    assert tuple(answer) == (row["id"], audit.get(row["id"]).sha256)
    assert state.events == ["persist", "remote", "persist"]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT stored FROM s3_audit_index").fetchone() == (1,)
    assert audit.get(row["id"]).record() == row
    assert audit.put(row).stored is True


def test_all_operations_require_bind():
    audit = S3Audit(State(), lambda: None, lambda: 0)
    for operation in (lambda: audit.put(record()), lambda: audit.get("bad"), lambda: audit.list(),
                      lambda: audit.add_followup("bad", {}), lambda: audit.followups("bad"), audit.flush, audit.close):
        with pytest.raises(RuntimeError, match="bind required"):
            operation()


def test_pending_is_explicit_and_survives_takeover(env):
    audit, state, path = env
    row = record()
    state.away = True
    answer = audit.put(row)
    assert answer.stored is False
    assert state.events[-1] == "persist"
    second = S3Audit(state, audit.persist, audit.clock).bind(database=lambda: sqlite3.connect(path), key=b"marker")
    pending = second.get(row["id"])
    assert pending.record() == row
    assert pending.storage_status == "pending"
    assert "not stored yet" in render_run(pending)
    state.away = False
    second.flush()
    assert second.get(row["id"]).storage_status == "stored"
    assert second.list()[0]["stored"] == 1


def test_persist_failure_is_not_success(env):
    audit, state, path = env
    def unavailable():
        raise Away()
    audit.persist = unavailable
    with pytest.raises(Away):
        audit.put(record())


def test_oldest_version_and_delete_evidence_are_visible(env):
    audit, state, path = env
    row = record()
    audit.put(row)
    remote = state.runs[row["id"]]
    remote.versions, remote.delete_marker = 2, True
    found = audit.get(row["id"])
    assert found.record() == row
    assert "Oldest available version" in render_run(found)
    assert found.delete_marker is True


def test_hash_and_mac_check_remote_bytes(env):
    audit, state, path = env
    row = record()
    audit.put(row)
    remote = state.runs[row["id"]]
    envelope = json.loads(remote.body)
    envelope["data"] = envelope["data"].replace("done", "evil")
    remote.body = canonical(envelope)
    assert not audit.get(row["id"]).intact
    envelope["data"] = canonical(row).decode()
    envelope["mac"] = "bad"
    remote.body = canonical(envelope)
    assert not audit.get(row["id"]).intact


def test_followups_sort_by_entry_time_and_keep_seals(env):
    audit, state, path = env
    rid = record()["id"]
    audit.add_followup(rid, dict(at=20, outcome="later"))
    audit.add_followup(rid, dict(at=10, outcome="earlier"))
    assert len(state.notes) == 2
    entries = audit.followups(rid)
    assert [entry["outcome"] for entry in entries] == ["earlier", "later"]
    assert all(entry["intact"] for entry in entries)


def test_pending_followup_keeps_id_and_bytes_on_retry(env):
    audit, state, path = env
    state.away = True
    result = audit.add_followup(record()["id"], dict(at=10, outcome="late"))
    assert result.stored is False
    state.away = False
    audit.flush()
    assert next(iter(state.notes))[1] == result.id


def test_index_is_bounded_and_old_links_still_work(env):
    audit, state, path = env
    for number in range(2002):
        audit.put(record(number))
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM s3_audit_index").fetchone() == (2000,)
    assert len(audit.list()) == 200
    assert audit.list()[0]["at"] == 2001
    assert audit.get(record(0)["id"]) is None  # independently generated ULID is not the old id
    oldest_id = next(iter(state.runs))
    assert audit.get(oldest_id).record()["at"] == 0


def test_pending_count_and_bytes_are_bounded_with_page_note(env, caplog):
    audit, state, path = env
    state.away = True
    first = record()
    audit.put(first)
    for number in range(2, 53):
        audit.put(record(number))
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM s3_audit_pending").fetchone() == (50,)
    assert audit.get(first["id"]).storage_status == "dropped"
    assert "dropped" in render_run(audit.get(first["id"]))
    assert "spool limit" in caplog.text
    huge = record(100)
    huge["rollup"] = "x" * (5 * 1024 * 1024)
    audit.put(huge)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COALESCE(SUM(LENGTH(body)),0) FROM s3_audit_pending").fetchone()[0] <= audit.PENDING_BYTES


def test_unavailable_store_does_not_look_like_missing_record(env):
    audit, state, path = env
    state.away = True
    with pytest.raises(Away):
        audit.get(record()["id"])
    with pytest.raises(Away):
        audit.followups(record()["id"])


def test_put_retries_failed_persistence_without_duplicate(env):
    audit, state, path = env
    row = record()
    def fail():
        raise Away()
    attempts = []
    def fail_after_delivery():
        attempts.append(True)
        if len(attempts) == 2:
            raise Away()
    audit.persist = fail_after_delivery
    with pytest.raises(Away):
        audit.put(row)
    audit.persist = lambda: state.events.append("persist")
    assert audit.put(row).stored
    assert state.events.count("remote") == 1


def test_flush_retries_persistence_after_queue_is_drained(env):
    audit, state, path = env
    state.away = True
    audit.put(record())
    state.away = False
    def fail():
        raise Away()
    audit.persist = fail
    with pytest.raises(Away):
        audit.flush()
    persisted = []
    audit.persist = lambda: persisted.append(True)
    audit.flush()
    assert persisted == [True]


def test_followup_retry_reuses_id_after_persistence_failure(env):
    audit, state, path = env
    def fail():
        raise Away()
    attempts = []
    def fail_after_delivery():
        attempts.append(True)
        if len(attempts) == 2:
            raise Away()
    audit.persist = fail_after_delivery
    rid, entry = record()["id"], dict(at=1, note="same operation")
    with pytest.raises(Away):
        audit.add_followup(rid, entry)
    audit.persist = lambda: None
    answer = audit.add_followup(rid, entry)
    assert len(state.notes) == 1
    assert next(iter(state.notes))[1] == answer.id


def test_pending_and_dropped_followups_show_on_parent_page(env):
    audit, state, path = env
    state.away = True
    rid = record()["id"]
    audit.add_followup(rid, dict(at=1))
    assert audit.followups(rid)[0]["storage_status"] == "pending"
    audit.PENDING_LIMIT = 1
    audit.add_followup(rid, dict(at=2))
    assert {entry["storage_status"] for entry in audit.followups(rid)} == {"pending", "dropped"}


def test_duplicate_is_refused_after_index_eviction(env):
    audit, state, path = env
    audit.INDEX_LIMIT = 1
    first = record(1)
    audit.put(first)
    audit.put(record(2))
    assert audit.put(first).stored is True


def test_malformed_remote_envelope_is_corrupt_not_server_error(env):
    audit, state, path = env
    row = record()
    audit.put(row)
    state.runs[row["id"]].body = b"{"
    assert audit.get(row["id"]).intact is False
    assert "MISMATCH" in render_run(audit.get(row["id"]))


def test_fenced_delivery_does_not_touch_state_database(env):
    audit, state, path = env
    def forbidden():
        raise AssertionError("must not persist state")
    audit.persist = forbidden
    row = record()
    assert audit.deliver(row).stored
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM s3_audit_index").fetchone() == (0,)


def test_takeover_retries_from_last_successful_pending_snapshot(env, tmp_path):
    audit, state, path = env
    snapshot = tmp_path / "confirmed.db"
    def persist():
        with sqlite3.connect(path) as source, sqlite3.connect(snapshot) as target:
            source.backup(target)
    audit.persist = persist
    state.away = True
    row = record()
    assert audit.put(row).stored is False
    state.away = False
    def fail():
        raise Away()
    audit.persist = fail
    with pytest.raises(Away):
        audit.flush()
    restored = tmp_path / "takeover.db"
    with sqlite3.connect(snapshot) as source, sqlite3.connect(restored) as target:
        source.backup(target)
    confirmed = []
    second = S3Audit(state, lambda: confirmed.append(True), audit.clock).bind(database=restored, key=b"marker")
    second.flush()
    assert confirmed == [True]
    assert second.get(row["id"]).intact
    assert second.list()[0]["stored"] == 1


@pytest.mark.parametrize("kind", ["run", "followup"])
def test_failed_persistence_retains_only_hash_receipts_outside_bounded_spool(env, kind):
    audit, state, path = env
    def fail():
        raise Away()
    audit.persist = fail
    run = record()["id"]
    for number in range(60):
        row = record(number)
        row["rollup"] = "x" * 100000
        with pytest.raises(Away):
            if kind == "run":
                audit.put(row)
            else:
                audit.add_followup(run, dict(at=number, note=row["rollup"]))
    with sqlite3.connect(path) as db:
        count, size = db.execute("SELECT COUNT(*),SUM(LENGTH(body)) FROM s3_audit_pending").fetchone()
    assert count <= 50 and size <= audit.PENDING_BYTES
    if kind == "run":
        assert not hasattr(audit, "_puts")
    else:
        assert all(isinstance(key[1], str) and len(key[1]) == 64 for key in audit._followups)
    audit.persist = lambda: None
    audit.flush()
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM s3_audit_pending").fetchone() == (0,)
    assert len(audit._followups) <= 200


def test_ten_thousand_offline_puts_leave_bounded_database(env):
    audit, state, path = env
    state.away = True
    first = None
    for number in range(10000):
        row = record(number)
        first = first or row
        assert audit.put(row).stored is False
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM s3_audit_index").fetchone()[0] == 2000
        assert db.execute("SELECT COUNT(*) FROM s3_audit_pending").fetchone()[0] == 50
        assert db.execute("SELECT COUNT(*) FROM s3_audit_dropped").fetchone()[0] == 0
    state.away = False
    audit.flush()
    assert len(state.runs) == 50
    assert path.stat().st_size < 2 * 1024 * 1024
    print("10,000 offline puts, recovered database bytes:", path.stat().st_size)


def test_oversized_entry_keeps_other_pending_records(env):
    audit, state, path = env
    state.away = True
    small = record()
    audit.put(small)
    huge = record(2)
    huge["rollup"] = "x" * audit.PENDING_BYTES
    assert audit.put(huge).stored is False
    assert audit.get(small["id"]).storage_status == "pending"
    assert audit.get(huge["id"]).storage_status == "dropped"


def test_followup_metadata_caps_and_incomplete_warning(env):
    audit, state, path = env
    state.away = True
    rid = record()["id"]
    audit.PENDING_LIMIT = 1
    for number in range(710):
        audit.add_followup(rid, dict(at=number))
    assert len(audit._followups) == 200
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM s3_audit_dropped").fetchone()[0] == 500
    assert all(entry["incomplete"] for entry in audit.followups(rid))
    assert all("others" in entry["note"] or "other follow-ups" in entry["note"] for entry in audit.followups(rid))


def test_same_id_different_record_hash_is_refused(env):
    audit, state, path = env
    row = record()
    audit.put(row)
    with pytest.raises(AuditExists):
        audit.put(dict(row, rollup="changed"))


@pytest.mark.parametrize("status,value,reason", [("retained", 1, None), ("none", 0, "no object lock"),
                          ("unlocked-retention", 0, "no default retention"), ("unknown", -1, "cannot be queried")])
def test_permanence_is_advisory_and_exports_gauge(env, caplog, status, value, reason):
    from ferry.metrics import Metrics
    audit, state, path = env
    state.permanence = lambda: status
    metrics = Metrics()
    assert audit.permanence(metrics) == value
    assert f"ferry_audit_object_lock {value}" in metrics.render()
    if reason:
        assert reason in caplog.text and "enable object lock" in caplog.text
        assert len(caplog.records) == 1
    else:
        assert not caplog.records


def test_permanence_exception_is_unknown_not_start_failure(env, caplog):
    audit, state, path = env
    def fail():
        raise Away()
    state.permanence = fail
    assert audit.permanence() == -1
    assert "cannot be queried" in caplog.text


def test_late_result_requires_remote_mac_verified_record(env):
    audit, state, path = env
    row = record()
    state.away = True
    audit.put(row)
    assert audit.late_result(row["id"]) is None
    state.away = False
    audit.flush()
    assert audit.late_result(row["id"]) == row
    state.runs[row["id"]].body = b'{}'
    assert audit.late_result(row["id"]) is None
    assert audit.late_result(record(2)["id"]) is None


def test_late_result_rejects_unsigned_and_wrong_seal(env):
    audit, state, path = env
    row = record()
    audit.put(row)
    audit.key = b"wrong"
    assert audit.late_result(row["id"]) is None
    audit.key = None
    assert audit.late_result(row["id"]) is None


@pytest.mark.parametrize("kind", ["run", "followup"])
def test_spool_eviction_forgets_real_module_transport_bodies(tmp_path, kind):
    from test_s3state import setup
    store, clock, db, remote = setup()
    audit = S3Audit(remote, lambda: None, clock).bind(database=tmp_path / "audit.db", key=b"key")
    store.away = True
    parent = record()["id"]
    for number in range(75):
        if kind == "run":
            audit.put(record(number))
        else:
            audit.add_followup(parent, dict(at=number, note="pending"))
        assert len(remote._records) <= audit.PENDING_LIMIT
        assert len(remote._ops) <= audit.PENDING_LIMIT
    with audit._connection() as connection:
        rows = connection.execute("SELECT * FROM s3_audit_pending").fetchall()
    expected = {f"runs/{r['run_id']}" if r["kind"] == "run" else
                f"followups/{r['run_id']}/{r['id']}" for r in rows}
    assert set(remote._records) == expected
    huge = "x" * (audit.PENDING_BYTES + 1)
    if kind == "run":
        row = record(100)
        row["rollup"] = huge
        assert not audit.put(row).stored
    else:
        assert not audit.add_followup(parent, dict(at=100, note=huge)).stored
    assert set(remote._records) == expected
    store.away = False
    audit.flush()
    assert not remote._records and not remote._ops
