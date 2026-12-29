#!/usr/bin/env python3
"""Prove combined S3 audit, inventory-block and job-page recovery with real processes.

Why: isolated adapter tests do not prove the active service's ordering over takeover.
Who: developers with Docker and the existing Python/Ansible test environment.
Usage: PYTHONPATH=src python deploy/local/s3/serve-audit-lab.py
Changes: creates one uniquely named disposable Ceph20.2.4 container, synthetic
repositories, private temporary files and owned child processes. No real endpoints,
keys or accounts. Git/HTTP/Ansible/S3 are real; the code host and human are fixtures.
"""
import argparse
import importlib.util
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
import uuid

SPEC = importlib.util.spec_from_file_location("serve_process_lab", Path(__file__).with_name("serve-process-lab.py"))
BASE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BASE)
from test_service import sign


def worker(arguments):
    import ferry.service
    from ferry.vcs.github import GitHubBackend
    original = ferry.service.Settings
    def settings(**values):
        values.update(audit_url=f"http://127.0.0.1:{arguments.port}", audit_auth="off",
                      job_timeout_minutes=arguments.timeout_minutes)
        return original(**values)
    ferry.service.Settings = settings
    # This code host contains only the synthetic developer from test_service.
    GitHubBackend.is_human = lambda self, user: user == "james"
    BASE.worker(arguments)


class Child(BASE.Child):
    def __init__(self, root, endpoint, bucket, *, timeout_minutes=5, continues=None):
        root.mkdir()
        if continues is not None:
            (root / "continues").write_text(str(continues))
        self.root = root
        self.port = BASE.port()
        self.log = (root / "service.log").open("w")
        self.process = subprocess.Popen(
            [sys.executable, __file__, "--worker", "--apply-lab", "--directory", str(root),
             "--endpoint", endpoint, "--bucket", bucket, "--port", str(self.port),
             "--timeout-minutes", str(timeout_minutes)], stdout=self.log, stderr=subprocess.STDOUT)

    def text(self, path):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as response:
            assert response.status == 200
            return response.read().decode()


def command(child, text):
    request = json.loads((child.root / "request.json").read_text())
    payload = json.loads(request["body"])
    if text == "/ferry apply":
        text += " --sha " + payload["comment"]["body"].split("--sha ", 1)[1]
    payload["comment"]["body"] = text
    payload["comment"]["id"] += time.monotonic_ns() % 100000000
    body = json.dumps(payload).encode()
    headers = {"X-GitHub-Event": "issue_comment", "X-GitHub-Delivery": uuid.uuid4().hex,
               "X-Hub-Signature-256": sign(body)}
    query = urllib.request.Request(f"http://127.0.0.1:{child.port}/webhook", body, headers, method="POST")
    deadline = time.monotonic() + 30
    while True:
        try:
            with urllib.request.urlopen(query, timeout=15) as response:
                assert response.status == 202
                return
        except urllib.error.HTTPError as error:
            if error.code != 503 or time.monotonic() >= deadline:
                raise
            time.sleep(0.25)



def finished(child, count):
    rows = child.get("/jobs")["jobs"]
    return rows if len(rows) == count and all(row["result"] not in ("queued", "running") for row in rows) else None


def page_id(child):
    comments = json.loads((child.root / "comments.json").read_text())
    links = [found for row in comments for found in re.findall(r"/runs/job/([0-9A-Z]{26})", row["body"])]
    return links[-1] if links else None


def fresh(root, endpoint, children, *, timeout_minutes):
    root.mkdir()
    bucket = "audit-" + uuid.uuid4().hex
    state = BASE.remote(endpoint, bucket)
    BASE.wait_for("new fixture bucket", lambda: state.store._request("PUT", "")[0] == 200)
    BASE.Persistence(state).initialize()
    child = Child(root / "first", endpoint, bucket, timeout_minutes=timeout_minutes)
    children.append(child)
    BASE.wait_for("first active owner", child.active)
    child.plan(1)
    return state, bucket, child


def terminal_statuses(children):
    entries = []
    for child in children:
        path = child.root / "statuses.json"
        if path.exists():
            entries.extend(json.loads(path.read_text()))
    latest = {}
    for entry in sorted(entries, key=lambda item: item["observed_at"]):
        latest[entry["context"]] = entry
    assert latest, "process lab never exercised commit-status publication"
    assert all(entry["state"] != "running" and entry["description"] != "running"
               for entry in latest.values()), latest
    return latest


def cutoff_case(root, endpoint, children):
    state, bucket, first = fresh(root, endpoint, children, timeout_minutes=0.1)
    command(first, "/ferry apply")
    BASE.wait_for("apply running", lambda: (first.root / "ansible-running").exists())
    pid = BASE.wait_for("live job link", lambda: page_id(first))
    BASE.wait_for("timed-out apply completion", lambda: finished(first, 2))
    [block] = first.get("/jobs")["inventory_blocks"]
    # The compact dispatch evidence is distinct from the one sealed audit report.
    keys = state.run_store.list("runs/")
    audit_ids = [key.removeprefix("runs/") for key in keys if re.fullmatch(r"runs/[0-9A-Z]{26}", key)]
    records = [json.loads(json.loads(state.read_run(rid).body)["data"]) for rid in audit_ids]
    applies = [record for record in records if record["action"] == "apply"]
    assert len(applies) == 1, applies
    record = applies[0]
    assert record["result"]["ended"] is False
    assert state.read_run(record["execution"]["run_id"]) is not None
    (first.root / "release").touch()
    first.process.terminate()
    assert first.process.wait(timeout=25) == 0
    second = Child(root / "second", endpoint, bucket, timeout_minutes=0.1, continues=first.root)
    children.append(second)
    BASE.wait_for("takeover after cutoff", second.active)
    assert second.get("/jobs")["inventory_blocks"] == [block]
    assert second.text(f"/runs/job/{pid}")
    assert json.loads(second.text(f"/runs/{record['id']}/record.json"))["id"] == record["id"]
    time.sleep(9)
    command(second, f"/ferry release homelab {block['code']} checked synthetic controller and hosts")
    BASE.wait_for("human fixture release", lambda: not second.get("/jobs")["inventory_blocks"])
    followups = state.read_followups(record["id"])
    entries = [json.loads(json.loads(body)["data"]) for _, body, _, _ in followups]
    assert any(entry.get("outcome") == "inventory_released" and entry.get("who") == "james"
               and "checked synthetic" in entry.get("reason", "") for entry in entries), entries
    latest = terminal_statuses([first, second])
    assert latest["ferry/apply: homelab"]["state"] == "failure", latest
    print("PASS: one full apply audit object; cutoff block survives takeover; job link answers; human release archived; status remains failed", flush=True)


def late_case(root, endpoint, children):
    state, bucket, first = fresh(root, endpoint, children, timeout_minutes=5)
    command(first, "/ferry apply")
    BASE.wait_for("old apply running", lambda: (first.root / "ansible-running").exists())
    pid = BASE.wait_for("old job link", lambda: page_id(first))
    first.process.send_signal(signal.SIGSTOP)
    second = Child(root / "second", endpoint, bucket, continues=first.root)
    children.append(second)
    BASE.wait_for("new owner after suspend", second.active, seconds=100)
    assert second.get("/jobs")["inventory_blocks"]
    assert second.text(f"/runs/job/{pid}")
    (first.root / "release").touch()
    first.process.send_signal(signal.SIGCONT)
    assert first.process.wait(timeout=100) != 0
    BASE.wait_for("clean late audit clears block", lambda: not second.get("/jobs")["inventory_blocks"], seconds=100)
    keys = state.run_store.list("runs/")
    records = [json.loads(json.loads(state.read_run(key.removeprefix("runs/")).body)["data"])
               for key in keys if re.fullmatch(r"runs/[0-9A-Z]{26}", key)]
    [result] = [record for record in records if record["action"] == "apply"]
    assert result["result"]["clean"] is True and result["result"]["ended"] is True
    assert second.text(f"/runs/job/{pid}")
    BASE.wait_for("late clean status correction", lambda: terminal_statuses([first, second])["ferry/apply: homelab"]["state"] == "success")
    print("PASS: suspended apply quarantined on takeover; fenced owner archived clean audit; exact late result lifted block", flush=True)


def lab(ceph_version="v20.2.4"):
    name = "ferry-s3-audit-" + uuid.uuid4().hex[:10]
    children = []
    with tempfile.TemporaryDirectory(prefix="ferry-s3-audit-proof-") as directory:
        root = Path(directory)
        try:
            subprocess.run(["docker", "run", "--detach", "--name", name, "--publish", "127.0.0.1::8000",
                            "--entrypoint", "bash", "--volume",
                            str(BASE.ROOT / "deploy/local/s3/start-ceph.sh") + ":/start-ceph.sh:ro",
                            "quay.io/ceph/ceph:" + ceph_version, "/start-ceph.sh"], check=True, stdout=subprocess.DEVNULL)
            endpoint = "http://" + subprocess.check_output(["docker", "port", name, "8000/tcp"], text=True).strip()
            cutoff_case(root / "cutoff", endpoint, children)
            late_case(root / "late", endpoint, children)
        except BaseException:
            for child in children:
                child.log.flush()
                print((child.root / "service.log").read_text()[-7000:], file=sys.stderr)
                comments = child.root / "comments.json"
                if comments.exists():
                    print(comments.read_text()[-5000:], file=sys.stderr)
            raise
        finally:
            for child in children:
                if child.process.poll() is None:
                    child.process.send_signal(signal.SIGCONT)
                    (child.root / "release").touch()
                child.stop()
            subprocess.run(["docker", "rm", "--force", name], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("PASS: owned service processes and audit-lab Ceph container removed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--ceph-version", default="v20.2.4")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--apply-lab", action="store_true")
    parser.add_argument("--directory")
    parser.add_argument("--endpoint")
    parser.add_argument("--bucket")
    parser.add_argument("--port", type=int)
    parser.add_argument("--timeout-minutes", type=float, default=5)
    arguments = parser.parse_args()
    worker(arguments) if arguments.worker else lab(arguments.ceph_version)
