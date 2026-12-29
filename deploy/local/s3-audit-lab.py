#!/usr/bin/env python3
"""Verify S3 audit records on a disposable real Ceph gateway.

Why: versioned buckets can ignore create-only PUTs; oldest records must survive.
Who: maintainers with Docker and the repository Python environment.
Usage: PYTHONPATH=src python deploy/local/s3-audit-lab.py --image quay.io/ceph/ceph:v20.2.4
Changes: creates and removes its own container and temporary local SQLite file.
Never reads credential files or contacts production. The test credentials are local.
"""
import argparse
from contextlib import ExitStack
from pathlib import Path
import subprocess
import tempfile
import time
import uuid


def inside(endpoint="http://127.0.0.1:8000"):
    from ferry.audit import new_run_id
    from ferry.s3audit import S3Audit
    from ferry.s3state import S3State
    from ferry.s3store import S3Store

    store = S3Store(endpoint, "audit-lab-" + uuid.uuid4().hex,
                    lambda: ("testkey", "testsecret", None))
    for attempt in range(120):
        try:
            if store._request("PUT", "")[0] == 200:
                break
        except Exception:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("Ceph did not become ready")
    versioning = b'<VersioningConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Status>Enabled</Status></VersioningConfiguration>'
    assert store._request("PUT", "", versioning, query={"versioning": ""})[0] == 200
    state = S3State(store)
    with tempfile.TemporaryDirectory(prefix="audit-lab-") as directory:
        persisted = []
        audit = S3Audit(state, lambda: persisted.append(True), time.time).bind(
            database=str(Path(directory) / "state.db"), key=b"local-test-marker")
        rid = new_run_id()
        record = dict(id=rid, repo="example/repo", change=1, action="apply", inventory="test",
                      sha="abc", at=time.time(), result={"verdict": "clean"}, rollup="complete")
        assert audit.put(record).stored
        assert audit.get(rid).record() == record
        audit.add_followup(rid, dict(at=2, outcome="later"))
        audit.add_followup(rid, dict(at=1, outcome="earlier"))
        assert [item["outcome"] for item in audit.followups(rid)] == ["earlier", "later"]
        # A direct unconditional PUT simulates a later version without changing the old record.
        changed = b'{"not":"the original sealed envelope"}'
        assert store._request("PUT", "runs/" + rid, changed)[0] == 200
        found = audit.get(rid)
        assert found.record() == record and found.versions == 2 and found.intact
        assert store._request("DELETE", "runs/" + rid)[0] == 204
        found = audit.get(rid)
        assert found.record() == record and found.delete_marker and found.intact
        audit.INDEX_LIMIT = 1
        other = dict(record, id=new_run_id(), at=time.time() + 1)
        assert audit.put(other).stored
        assert len(audit.list()) == 1 and audit.get(rid).record() == record
        # Observe the target's create-only behavior separately from state-layer protection.
        first = store.add("condition-check", b"first")
        second = store.add("condition-check", b"second")
        print("versioned create-only answers:", type(first).__name__, type(second).__name__, flush=True)
        print("audit versioned record, oldest version, delete marker, follow-ups, old link: passed", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="quay.io/ceph/ceph:v20.2.4")
    parser.add_argument("--inside", action="store_true")
    args = parser.parse_args()
    if args.inside:
        inside()
        return
    root = Path(__file__).resolve().parents[2]
    name = "ferry-s3-audit-" + uuid.uuid4().hex[:10]
    with ExitStack() as cleanup:
        cleanup.callback(subprocess.run, ["docker", "rm", "--force", name],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["docker", "run", "--detach", "--name", name,
                        "--volume", str(root / "deploy/local/s3/start-ceph.sh") + ":/start-ceph.sh:ro",
                        "--publish", "127.0.0.1::8000",
                        "--entrypoint", "bash", args.image, "/start-ceph.sh"], check=True)
        subprocess.run(["docker", "exec", name, "ceph", "--version"], check=True)
        port = subprocess.check_output(["docker", "port", name, "8000/tcp"], text=True).strip().rsplit(":", 1)[1]
        inside("http://127.0.0.1:" + port)


if __name__ == "__main__":
    main()
