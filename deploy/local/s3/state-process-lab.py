#!/usr/bin/env python3
"""Exercise S3State across real processes, suspend, crashes and gateway outages.

Why: fake schedules cannot establish actual process/SQLite/S3 behavior.
Who: developers with Docker, the selected Ceph image and Python 3.13.
Usage: PYTHONPATH=src python deploy/local/s3/state-process-lab.py --ceph-version v20.2.4
Changes: creates/removes ONE uniquely named disposable local container; creates
throwaway buckets and keys only there, plus private temporary SQLite files.
Signals only its child processes and its container's first gateway. Reads no
credential files. Run and follow-up records use an object-locked audit bucket.
"""
import argparse
import json
from pathlib import Path
import selectors
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

from ferry.s3state import Away, Fenced, InvalidState, S3State, UnsafeStateBucket
from ferry.s3store import S3Store, StoreError

ROOT = Path(__file__).resolve().parents[3]
VERSIONING = (b'<VersioningConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
              b'<Status>Enabled</Status></VersioningConfiguration>')
RETENTION = (b'<ObjectLockConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
             b'<ObjectLockEnabled>Enabled</ObjectLockEnabled><Rule><DefaultRetention>'
             b'<Mode>COMPLIANCE</Mode><Days>1</Days></DefaultRetention></Rule></ObjectLockConfiguration>')


def store(endpoint, bucket):
    return S3Store(endpoint, bucket, lambda: ("testkey", "testsecret", None),
                   connect_timeout=1, read_timeout=5)  # Ceph's first pool write can take three seconds.


def facts(path):
    with sqlite3.connect(path) as connection:
        return [row[0] for row in connection.execute("select value from facts order by value")]


def worker(args):
    path = Path(args.directory) / (args.worker + ".sqlite")
    with sqlite3.connect(path) as connection:
        connection.execute("create table if not exists facts (value integer primary key)")
    state = S3State(store(args.endpoint, args.bucket), store(args.endpoint, args.audit))
    receipt = None
    job = None
    result = Path(args.directory) / (args.worker + ".result")
    for line in sys.stdin:
        command = json.loads(line)
        operation = command["operation"]
        answer = {"ok": True}
        try:
            if operation == "initialize":
                state.initialize(path)
            elif operation == "acquire":
                answer["acquired"] = state.acquire(path)
                answer["epoch"] = state.epoch
                if answer["acquired"]:
                    answer["facts"] = facts(path)
            elif operation == "renew":
                state.renew()
            elif operation == "save":
                with sqlite3.connect(path) as connection:
                    connection.execute("insert or ignore into facts values (?)", (command["fact"],))
                receipt = state.save(path)
            elif operation == "gate":
                answer.update(ready=state.may_start(), apply=state.may_start_apply(receipt),
                              versioning=state.versioning_status, epoch=state.epoch)
            elif operation == "run":
                body = json.dumps({"run_id": command["id"], "outcome": "finished"}, sort_keys=True).encode()
                state.write_run(command["id"], body)
            elif operation == "read":
                record = state.read_run(command["id"])
                answer["record"] = None if record is None else json.loads(record.body)
                if record:
                    answer.update(versions=record.versions, marker=record.delete_marker)
            elif operation == "job_start":
                assert state.may_start_apply(receipt), "job start gate closed"
                # A real child keeps running even while the gateway is gone.
                code = ("import json,pathlib,sys,time; time.sleep(2); "
                        "pathlib.Path(sys.argv[1]).write_text(json.dumps({'run_id':'outage','outcome':'finished'}))")
                job = subprocess.Popen([sys.executable, "-c", code, str(result)])
            elif operation == "job_finished":
                answer["finished"] = job is not None and job.poll() == 0 and result.exists()
            elif operation == "job_save":
                state.write_run("outage", result.read_bytes())
            elif operation == "flush":
                state.flush_results()
            elif operation == "permanence":
                answer["permanence"] = state.permanence()
            elif operation == "quit":
                break
            else:
                raise AssertionError("unknown lab operation")
        except (Away, Fenced, InvalidState, UnsafeStateBucket) as error:
            answer = {"ok": False, "error": type(error).__name__, "reason": getattr(error, "reason", None)}
        print(json.dumps(answer), flush=True)


class Process:
    def __init__(self, arguments, name):
        command = [sys.executable, str(Path(__file__).resolve()), "--worker", name, *arguments]
        self.child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      text=True, bufsize=1)
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.child.stdout, selectors.EVENT_READ)

    def call(self, operation, **fields):
        self.child.stdin.write(json.dumps(dict(operation=operation, **fields)) + "\n")
        self.child.stdin.flush()
        assert self.selector.select(30), "child response timed out: " + operation
        answer = self.child.stdout.readline()
        assert answer, "child exited during " + operation
        return json.loads(answer)

    def stop(self):
        if self.child.poll() is None:
            self.child.send_signal(signal.SIGCONT)
            self.child.terminate()
            self.child.wait(timeout=10)
        self.selector.close()


def wait_for(description, function, seconds=120):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            answer = function()
            if answer:
                return answer
        except StoreError:
            pass
        time.sleep(.2)
    raise AssertionError("timed out: " + description)


def expect(answer, **fields):
    assert all(answer.get(key) == value for key, value in fields.items()), (answer, fields)
    return answer


def lab(ceph_version):
    name = "ferry-state-" + uuid.uuid4().hex[:10]
    processes = []
    try:
        subprocess.run(["docker", "run", "--detach", "--name", name,
                        "--publish", "127.0.0.1::8000", "--entrypoint", "bash",
                        "--volume", str(ROOT / "deploy/local/s3/start-ceph.sh") + ":/start-ceph.sh:ro",
                        "quay.io/ceph/ceph:" + ceph_version, "/start-ceph.sh"], check=True,
                       stdout=subprocess.DEVNULL)
        subprocess.run(["docker", "exec", name, "ceph", "--version"], check=True)
        port = subprocess.check_output(["docker", "port", name, "8000/tcp"], text=True).strip()
        endpoint = "http://" + port
        bucket, audit = "state-" + uuid.uuid4().hex, "audit-" + uuid.uuid4().hex
        control, records = store(endpoint, bucket), store(endpoint, audit)
        wait_for("gateway", lambda: control._request("PUT", "")[0] == 200)
        assert records._request("PUT", "", headers={"x-amz-bucket-object-lock-enabled": "true"})[0] == 200
        assert records._request("PUT", "", RETENTION, query={"object-lock": ""})[0] == 200
        with tempfile.TemporaryDirectory(prefix="state-lab-") as directory:
            arguments = ["--endpoint", endpoint, "--bucket", bucket, "--audit", audit,
                         "--directory", directory]
            first, second, third = [Process(arguments, str(index)) for index in range(3)]
            processes.extend((first, second, third))
            expect(first.call("initialize"), ok=True)
            expect(first.call("acquire"), ok=True, acquired=True, facts=[])
            expect(first.call("save", fact=1), ok=True)
            expect(first.call("permanence"), ok=True, permanence="retained")
            expect(second.call("acquire"), ok=True, acquired=False)
            expect(third.call("acquire"), ok=True, acquired=False)
            first.child.kill()  # SIGKILL cannot run a local cleanup or release.
            first.child.wait(timeout=10)
            time.sleep(61)
            expect(second.call("acquire"), ok=True, acquired=True, facts=[1])
            print("SIGKILL: successor loaded confirmed fact 1", flush=True)
            expect(second.call("save", fact=2), ok=True)
            expect(third.call("acquire"), ok=True, acquired=False)
            second.child.send_signal(signal.SIGSTOP)
            time.sleep(61)
            expect(third.call("acquire"), ok=True, acquired=True, facts=[1, 2])
            expect(third.call("save", fact=3), ok=True)
            second.child.send_signal(signal.SIGCONT)
            expect(second.call("gate"), ok=True, ready=False, apply=False)
            expect(second.call("save", fact=99), ok=False, error="Fenced")
            expect(second.call("run", id="late"), ok=True)
            expect(third.call("read", id="late"), ok=True,
                   record={"run_id": "late", "outcome": "finished"})
            print("SIGSTOP 61s/SIGCONT: stale owner fenced; late result recovered", flush=True)

            # Renew first: lab assertions themselves do not extend lease validity.
            expect(third.call("renew"), ok=True)
            expect(third.call("save", fact=4), ok=True)
            expect(third.call("job_start"), ok=True)
            subprocess.run(["docker", "exec", name, "pkill", "-TERM", "-f", "^radosgw -n client.rgw.a"], check=True)
            expect(third.call("renew"), ok=False, error="Away")
            expect(third.call("gate"), ok=True, ready=False, apply=False)
            wait_for("running job finishes without S3", lambda: third.call("job_finished")["finished"], seconds=10)
            expect(third.call("job_save"), ok=False, error="Away")
            subprocess.run(["docker", "exec", name, "radosgw", "-n", "client.rgw.a"], check=True)
            wait_for("gateway restarted", lambda: control.get("lease"))
            expect(third.call("flush"), ok=True)
            expect(third.call("renew"), ok=True)
            expect(third.call("save", fact=4), ok=True)
            expect(third.call("read", id="outage"), ok=True,
                   record={"run_id": "outage", "outcome": "finished"})
            print("gateway stopped/restarted: running child finished; queued result persisted", flush=True)

            versions = records.versions("runs/late")
            assert len(versions) == 1
            original = versions[0]
            status, headers, _ = records._request("GET", "runs/late", query={"versionId": original.version_id})
            assert status == 200 and {key.lower(): value for key, value in headers.items()}.get("x-amz-object-lock-mode") == "COMPLIANCE"
            assert records._request("PUT", "runs/late", b"shadow")[0] == 200
            assert records._request("DELETE", "runs/late")[0] == 204  # Hiding marker, not a version deletion.
            expect(third.call("read", id="late"), ok=True, versions=2, marker=True,
                   record={"run_id": "late", "outcome": "finished"})
            assert records._request("DELETE", "runs/late", query={"versionId": original.version_id})[0] == 403
            print("object lock: oldest version survives shadow/marker; retained deletion refused", flush=True)

            before = control.get("state")
            assert control._request("PUT", "", VERSIONING, query={"versioning": ""})[0] == 200
            if ceph_version in ("v19.2.3", "v20.2.0"):
                expect(third.call("renew"), ok=False, error="Away", reason="versioning")
                expect(third.call("gate"), ok=True, ready=False, apply=False)
                expect(third.call("save", fact=5), ok=False, error="Away", reason="versioning")
                assert control.get("state").body == before.body
                print("live versioning: observed refusal; no starts; confirmed state unchanged", flush=True)
            else:
                deadline = time.monotonic() + 72
                while True:
                    expect(third.call("renew"), ok=True)
                    answer = third.call("gate")
                    if answer["versioning"] == "enabled":
                        break
                    assert time.monotonic() < deadline, answer
                    time.sleep(1)
                expect(answer, ok=True, ready=False, apply=False)
                epoch = answer["epoch"]
                expect(third.call("save", fact=5), ok=True)
                # Stop EVERY old copy before copying either ownership object.
                for process in processes:
                    process.stop()
                processes.clear()
                replacement = "fresh-" + uuid.uuid4().hex
                destination = store(endpoint, replacement)
                assert destination._request("PUT", "")[0] == 200
                assert control._request("PUT", "switches", b"opaque-switches")[0] == 200
                for key in ("lease", "state", "switches"):
                    current = control.get(key)
                    assert current is not None
                    assert destination._request("PUT", key, current.body)[0] == 200
                    assert destination.get(key).body == current.body
                assert destination.versioning() == "off"
                replacement_arguments = ["--endpoint", endpoint, "--bucket", replacement,
                                         "--audit", audit, "--directory", directory]
                migrated = Process(replacement_arguments, "migrated")
                processes.append(migrated)
                expect(migrated.call("acquire"), ok=True, acquired=False)
                time.sleep(61)
                expect(migrated.call("acquire"), ok=True, acquired=True,
                       facts=[1, 2, 3, 4, 5], epoch=epoch + 1)
                expect(migrated.call("save", fact=6), ok=True)
                expect(migrated.call("gate"), ok=True, ready=True, apply=True)
                expect(migrated.call("read", id="late"), ok=True, versions=2, marker=True,
                       record={"run_id": "late", "outcome": "finished"})
                print("live versioning: starts latched closed; stopped all copies; new-bucket migration preserved rows, epoch + 1 and audit; apply permitted", flush=True)
    finally:
        for process in processes:
            process.stop()
        subprocess.run(["docker", "rm", "--force", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    print("state process lab: PASS; owned processes/container removed", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("worker", "endpoint", "bucket", "audit", "directory"):
        parser.add_argument("--" + name)
    parser.add_argument("--ceph-version", default="v20.2.4")
    arguments = parser.parse_args()
    if arguments.worker is not None:
        worker(arguments)
    else:
        lab(arguments.ceph_version)


if __name__ == "__main__":
    main()
