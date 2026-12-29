"""S3 audit wiring at service publication, recovery and process-local output boundaries."""
import base64
import json
import sqlite3
import threading
from contextlib import contextmanager
import zlib

import pytest

from ferry.audit import new_run_id
from ferry.runner import RunRequest
from ferry.s3audit import S3Audit
from ferry.service import Job
from test_gitlab_service import World as GitLabWorld
from test_s3audit import record
from test_s3serve import owner
from test_s3serve_recovery import attach, clean_result
from test_s3state import FakeS3
from test_service import World, clean_run


class AuditS3(FakeS3):
    def list(self, prefix):
        return [key for key in self.objects if key.startswith(prefix)]


def snapshot(store):
    body = json.loads(zlib.decompress(store.get("state").body))
    connection = sqlite3.connect(":memory:")
    connection.deserialize(base64.b64decode(body["database"]))
    return connection


def configure(world, store):
    current = attach(world, store)
    world.svc.standby = False
    world.svc.settings.audit_url = "https://ferry.example"
    world.svc.settings.audit_auth = "off"
    world.svc.setup_audit()
    world.svc.state.saw_head(1, world.sha, world.svc.clock() - 120)
    return current


@pytest.mark.parametrize("kind", ["github", "gitlab"])
def test_host_acknowledgements_follow_real_snapshot(repo, tmp_path, monkeypatch, kind):
    world = (World if kind == "github" else GitLabWorld)(repo, tmp_path / "world", runs=(clean_run(),))
    store = AuditS3()
    current = configure(world, store)
    world.svc.settings.commit_status = True
    checks = []
    failures = []
    def confirmed(effect):
        # Some code-host helpers deliberately catch publication exceptions. Collect
        # failures as well as raising so such a catch cannot make this assertion pass.
        try:
            with snapshot(store) as saved, sqlite3.connect(current.path) as local:
                for table in ("deliveries", "jobs", "heads", "inventory_safety", "live_jobs", "live_runs"):
                    expected = local.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                    assert saved.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() == expected, (effect, table)
            checks.append(effect)
        except AssertionError as error:
            failures.append(str(error))
            raise
    for method in ("post_note", "edit_note", "set_status"):
        original = getattr(world.svc.vcs, method)
        def publish(*args, _method=method, _original=original, **kwargs):
            confirmed(_method)
            return _original(*args, **kwargs)
        monkeypatch.setattr(world.svc.vcs, method, publish)
    try:
        if kind == "github":
            answer = world.deliver("issue_comment", world.comment_event("/ferry plan"))
        else:
            answer = world.deliver("Note Hook", world.note_event("/ferry plan"))
        assert answer[0] == 202
        confirmed("webhook accepted")
        [result] = world.drain()
        assert result["ok"], result
        assert not failures
        assert "post_note" in checks and "edit_note" in checks and "set_status" in checks
        [entry] = world.svc.audit.store.list()
        assert world.svc.audit.store.get(entry["id"]).intact
        assert len([key for key in store.objects if key.startswith("runs/")]) == 1
    finally:
        current.release()


def test_new_process_private_output_is_not_restored(repo, tmp_path):
    world = World(repo, tmp_path / "world")
    store = AuditS3()
    first = configure(world, store)
    first_path = first.path
    rid = new_run_id()
    first.audit_store.live_begin(rid, repo="acme/ansible", change=1, action="apply",
                                 inventory="homelab", scope="all", started=1)
    first.audit_store.live_append(rid, [(1, "old private output")])
    first.persist()
    first.release()
    second = owner(store)
    assert second.claim()
    try:
        assert second.path != first_path
        audit = S3Audit(second.remote, second.persist, lambda: 2,
                        persist_later=second.persist_later).bind(database=second.path, key=world.svc.audit_key())
        assert audit.live_get(rid) is not None
        events = audit.live_events(rid)
        assert "old private output" not in str(events)
        assert "isn't available" in audit.live_get(rid)["meta"]["output_notice"]
    finally:
        second.release()


@pytest.mark.parametrize("job", [23, None])
@pytest.mark.parametrize("mismatch", [None, "run_id", "job", "inventory", "sha", "clean", "ended"])
def test_only_exact_clean_audit_result_lifts_block(repo, tmp_path, mismatch, job):
    world = World(repo, tmp_path / "world")
    store = AuditS3()
    current = configure(world, store)
    rid = new_run_id()
    row = dict(run_id="dispatch-late", audit_id=rid, job=job, inventory="homelab", sha=world.sha,
               pr=1, hosts=[], started=world.svc.clock() - 100, deadline=world.svc.clock() - 1,
               reason="ferry ended while it ran", at=world.svc.clock())
    current.state.block_put(row)
    value = record()
    value.update(id=rid, execution={key: row[key] for key in ("run_id", "job", "inventory", "sha")},
                 result={"clean": True, "ended": True})
    if mismatch in ("clean", "ended"):
        value["result"][mismatch] = False
    elif mismatch:
        value["execution"][mismatch] = "other"
    try:
        assert world.svc.audit.put(value).stored
        world.svc.inventory_blocks.reconcile()
        assert bool(current.state.blocks()) is (mismatch is not None)
        if mismatch is None:
            [release] = current.state.block_audit()
            assert release["audit_saved"]
            assert world.svc.audit.store.followups(rid)[0]["outcome"] == "inventory_released"
    finally:
        current.release()


def test_page_notification_is_deferred_but_recovery_saves(repo, tmp_path):
    from test_stop import until
    world = World(repo, tmp_path / "world")
    store = AuditS3()
    current = configure(world, store)
    try:
        pid = new_run_id()
        current.audit_store.live_job_begin(pid, dict(job=1, opened=1, ended=None))
        assert current.dirty
        assert until(lambda: not current.dirty, seconds=4)
        with snapshot(store) as saved:
            assert saved.execute("SELECT id FROM live_jobs WHERE id=?", (pid,)).fetchone() == (pid,)
    finally:
        current.release()


def test_unavailable_audit_is_explicit_in_original_comment(repo, tmp_path, monkeypatch):
    from ferry.s3state import Away
    world = World(repo, tmp_path / "world", runs=(clean_run(),))
    store = AuditS3()
    current = configure(world, store)
    original = current.remote.write_run
    def unavailable(*args):
        raise Away()
    monkeypatch.setattr(current.remote, "write_run", unavailable)
    try:
        assert world.deliver("issue_comment", world.comment_event("/ferry plan"))[0] == 202
        assert world.drain()[0]["ok"]
        assert any("audit record is not stored yet" in note["body"] for note in world.comments)
        historical = [note["body"] for note in world.comments]
        monkeypatch.setattr(current.remote, "write_run", original)
        current.audit_store.flush()
        assert [note["body"] for note in world.comments] == historical
        assert all(row["stored"] for row in current.audit_store.list())
    finally:
        current.release()


def test_cutoff_completion_uses_inventory_before_persistence(repo, tmp_path, monkeypatch):
    world = World(repo, tmp_path / "world")
    current = configure(world, AuditS3())
    manager = world.svc.inventory_blocks
    started = threading.Event()
    holding_persistence = threading.Event()
    errors = []
    original = current.mutation
    @contextmanager
    def mutation():
        with original():
            holding_persistence.set()
            yield
    with manager.execution("homelab", world.sha, 1, []) as execution:
        result = clean_result()
        result.timed_out = True
        monkeypatch.setattr(current, "mutation", mutation)
        def complete():
            started.set()
            try:
                execution["record_result"](result)
            except BaseException as error:
                errors.append(error)
        with manager.mutex:
            thread = threading.Thread(target=complete)
            thread.start()
            assert started.wait(2)
            # A reverse-order callback reaches persistence while admission holds
            # inventory. The fixed callback cannot hold persistence here.
            holding_persistence.wait(0.5)
            acquired = current.mutex.acquire(timeout=0.5)
            if acquired:
                current.mutex.release()
        thread.join(5)
        assert acquired and not thread.is_alive() and not errors
    current.release()


@pytest.mark.parametrize("mismatch", [None, "signature", "job", "ended"])
def test_compact_completion_recovers_without_full_audit(repo, tmp_path, mismatch):
    from ferry import render
    world = World(repo, tmp_path / "world")
    current = configure(world, AuditS3())
    row = dict(run_id="compact-dispatch", job=23, inventory="homelab", sha=world.sha,
               pr=1, hosts=[], started=1, deadline=2, audit_id=new_run_id())
    try:
        current.state.safety_put("running", row["run_id"], row)
        value = {**row, "ok": True, "ended": mismatch != "ended", "at": 3,
                 "deferred": {"example-host": {"reasons": ["busy"]}}}
        if mismatch == "job":
            value["job"] = 99
        value["marker"] = render.marker("apply", value, b"wrong" if mismatch == "signature" else world.svc.marker_key())
        current.remote.write_run(row["run_id"], json.dumps(value).encode())
        world.svc.inventory_blocks.recover(startup=True)
        world.svc.inventory_blocks.reconcile()
        assert bool(current.state.blocks()) is (mismatch is not None)
        if mismatch is None:
            assert not current.state.safety_rows("running")
            [host] = current.state.defer_rows("homelab")
            assert host["run_id"] == row["audit_id"]
    finally:
        current.release()


@pytest.mark.parametrize("kind", ["github", "gitlab"])
@pytest.mark.parametrize("effect", ["result", "status"])
def test_individual_publication_saves_dirty_page(repo, tmp_path, monkeypatch, kind, effect):
    world = (World if kind == "github" else GitLabWorld)(repo, tmp_path / "world")
    store = AuditS3()
    current = configure(world, store)
    world.svc.settings.commit_status = True
    job = Job("plan", 1, world.sha, inventory="homelab")
    job.id = current.state.open_job(dict(action="plan", pr=1, sha=world.sha, started=1))
    world.svc._open_page(job)
    failures = []
    observed = []
    def publish(*args, **kwargs):
        with snapshot(store) as saved:
            if saved.execute("SELECT id FROM live_jobs WHERE id=?", (job.page.id,)).fetchone() is None:
                failures.append("page link preceded its snapshot")
        observed.append(True)
        from ferry.vcs.base import Note
        return Note(1, "ferry", "fixture")
    try:
        if effect == "status":
            monkeypatch.setattr(world.svc.vcs, "set_status", publish)
            world.svc._post_status(world.sha, "plan", "homelab", "pending", "fixture", job)
        else:
            monkeypatch.setattr(world.svc.vcs, "post_note", publish)
            world.svc._post_result(job, 1, "fixture")
        assert observed and not failures
    finally:
        current.release()


@pytest.mark.parametrize("kind", ["github", "gitlab"])
def test_webhook_answer_follows_delivery_save(repo, tmp_path, kind):
    from test_service import sign
    world = (World if kind == "github" else GitLabWorld)(repo, tmp_path / "world")
    store = AuditS3()
    current = configure(world, store)
    if kind == "github":
        body = json.dumps({"repository": {"full_name": "acme/ansible"}}).encode()
        headers = {"X-GitHub-Event": "ping", "X-GitHub-Delivery": "answer-proof",
                   "X-Hub-Signature-256": sign(body)}
    else:
        body = json.dumps({"project": {"id": 9, "path_with_namespace": "acme/ansible"}}).encode()
        headers = {"X-Gitlab-Event": "Push Hook", "X-Gitlab-Token": "glsecret",
                   "X-Gitlab-Event-UUID": "answer-proof"}
    observed = []
    def respond(status, text):
        with snapshot(store) as saved:
            assert saved.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0] > 0
        observed.append(status)
    try:
        result = world.svc.receive(headers, body, respond)
        if not observed:
            respond(*result)
        assert observed == [200 if kind == "github" else 202]
    finally:
        current.release()


@pytest.mark.parametrize("kind", ["github", "gitlab"])
def test_apply_audit_job_identity_does_not_leak_internal_marker_fields(repo, tmp_path, kind):
    from ferry import render
    world = (World if kind == "github" else GitLabWorld)(repo, tmp_path / "world",
                                                       runs=(clean_run(), clean_run()))
    current = configure(world, AuditS3())
    def command(text):
        if kind == "github":
            return world.deliver("issue_comment", world.comment_event(text))
        return world.deliver("Note Hook", world.note_event(text))
    try:
        assert command("/ferry plan")[0] == 202
        assert world.drain()[0]["ok"]
        if kind == "github":
            world.reviews.append({"user": {"login": "james"}, "state": "APPROVED", "commit_id": world.sha})
        else:
            world.approved_by.append({"user": {"username": "alice"}, "approved_at": "2026-11-20T12:05:00Z"})
        assert command("/ferry apply")[0] == 202
        assert world.drain()[0]["ok"]
        [entry] = [row for row in current.audit_store.list() if row["action"] == "apply"]
        record = current.audit_store.get(entry["id"]).record()
        notes = world.comments if kind == "github" else world.notes
        markers = [render.trusted_marker(note["body"], world.svc.marker_key()) for note in notes]
        [marker] = [value for kind, value in filter(None, markers) if kind == "apply"]
        assert record["execution"]["job"] == marker["job"]
        assert isinstance(marker["job"], int) and marker["job"] > 0
        assert not any(key.startswith("_") for key in marker)
    finally:
        current.release()
