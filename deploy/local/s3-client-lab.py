#!/usr/bin/env python3
"""Exercise conditional S3 saves and check conditional-write safety mutations.

Why: leases need a winner that knows it won, even when the PUT reply disappears.
Who: maintainers, with Docker and this repository's test environment.
Usage: python deploy/local/s3-client-lab.py --ceph
       python deploy/local/s3-client-lab.py --mutations
Its helpers are in s3/: start-ceph.sh and lossy_proxy.py. Changes: creates
one disposable local Ceph container and random test keys, then removes it. Races
run inside that container, without published ports. Reads no credential files.
Lossy runs also inject one bounded read-back outage per writer after a dropped
PUT reply: the supplied proxy drops PUT replies but leaves GET replies intact.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from ferry.s3store import AccessDenied, LOST, S3Store, StoreError, Undecided, Written


ROOT = Path(__file__).resolve().parents[2]


def run_mutations():
    """Patch only the child interpreter's module; the worktree stays untouched."""
    mutations = {
        "400 retry loses save": (
            '        observed, read_failed = None, False\n        try:\n            observed = self._get(save.key)\n        except StoreError:\n            read_failed = True\n        if read_failed:\n            raise Undecided(save, status=status, code=code)',
            '        if resuming and status == 400:\n            raise StoreError("S3 write refused")\n        observed, read_failed = None, False\n        try:\n            observed = self._get(save.key)\n        except StoreError:\n            read_failed = True\n        if read_failed:\n            raise Undecided(save, status=status, code=code)'),
        "408 first send refused": (
            '            if status in (200, 201) and response.get("etag"):',
            '            if status == 408:\n                raise WriteRefused(save, status, code)\n            if status in (200, 201) and response.get("etag"):'),
        "Lost without etag comparison": (
            'and observed[0].etag.strip(\'"\') == save.condition[1].strip(\'"\'))',
            "and False)"),
        "drop If-Match": (
            'headers = {condition: value, "x-amz-meta-ferry-save-id": save.save_id}',
            'headers = {"x-amz-meta-ferry-save-id": save.save_id} if condition == "if-match" else {condition: value, "x-amz-meta-ferry-save-id": save.save_id}'),
        "412 final without readback": (
            '        observed, read_failed = None, False\n        try:\n            observed = self._get(save.key)\n        except StoreError:\n            read_failed = True\n        if read_failed:\n            raise Undecided(save, status=status, code=code)\n        if observed and observed[1] == save.save_id:\n            return Written(observed[0].etag)\n        unchanged =',
            '        if status == 412:\n            return LOST\n        observed, read_failed = None, False\n        try:\n            observed = self._get(save.key)\n        except StoreError:\n            read_failed = True\n        if read_failed:\n            raise Undecided(save, status=status, code=code)\n        if observed and observed[1] == save.save_id:\n            return Written(observed[0].etag)\n        unchanged ='),
        "writer instead of save id": (
            'Save(key, body, condition, uuid.uuid4().hex)', 'Save(key, body, condition, "writer")'),
        "skip wrong-etag probe": (
            'if self._send(wrong_save, quoted=quoted, switch=False) != LOST:', 'if False:'),
        "new id in retry": (
            '        return self._send(save, resuming=True)\n\n    def _send(self, save, resuming=False, *, quoted=None, switch=True):',
            '        return self._send(Save(save.key, save.body, save.condition, uuid.uuid4().hex), resuming=True)\n\n    def _send(self, save, resuming=False, *, quoted=None, switch=True):'),
        "retry Lost without readback": (
            '        if observed and observed[1] == save.save_id:\n            return Written(observed[0].etag)\n        return self._send(save, resuming=True)',
            '        if observed:\n            return LOST\n        return self._send(save, resuming=True)'),
    }
    mutations["skip alternate proof"] = ('self._prove_match(not quoted)', 'pass')
    mutations["new id on form switch"] = (
        'result = self._send(save, resuming=True, quoted=not quoted, switch=False)',
        'result = self._send(Save(save.key, save.body, save.condition, uuid.uuid4().hex), resuming=True, quoted=not quoted, switch=False)')
    tests = {
        "400 retry loses save": "test_s3store.py::test_other_4xx_keeps_save_without_guessing",
        "408 first send refused": "test_s3store.py::test_uncertain_answer_after_storage_recovers_written",
        "Lost without etag comparison": "test_s3store_forms.py::test_form_changes_back_and_forth_preserve_save_identity",
        "drop If-Match": "test_s3store.py::test_create_get_replace_and_stale_refusal",
        "412 final without readback": "test_s3store.py::test_own_success_resolved_by_save_id",
        "writer instead of save id": "test_s3store.py::test_create_get_replace_and_stale_refusal",
        "skip wrong-etag probe": "test_s3store.py::test_probe_rejects_unsafe_server",
        "new id in retry": "test_s3store.py::test_retry_sends_original_replace_condition_and_id",
        "retry Lost without readback": "test_s3store.py::test_retry_retains_save_after_lost_reply_and_failed_readback",
        "skip alternate proof": "test_s3store_forms.py::test_ignored_alternate_form_never_reaches_real_save",
        "new id on form switch": "test_s3store_forms.py::test_form_changes_back_and_forth_preserve_save_identity",
    }
    driver = '''import sys
from pathlib import Path
import ferry.s3store as module
import pytest
source = Path(module.__file__).read_text()
old, new, test, temporary = sys.argv[1:]
assert source.count(old) == 1
exec(compile(source.replace(old, new), module.__file__, "exec"), module.__dict__)
raise SystemExit(pytest.main(["-q", "tests/" + test, "--basetemp=" + temporary]))
'''
    with tempfile.TemporaryDirectory(prefix="cmut-") as temporary:
        for number, (name, (old, new)) in enumerate(mutations.items()):
            result = subprocess.run([sys.executable, "-c", driver, old, new, tests[name],
                                     str(Path(temporary) / str(number))], cwd=ROOT,
                                    universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            killed = result.returncode == 1 and " failed" in result.stdout and "ERROR collecting" not in result.stdout
            print("Mutation {}: {}".format(name, "REJECTED" if killed else "NOT VERIFIED"), flush=True)
            if not killed:
                print(result.stdout, flush=True)
                raise RuntimeError("mutation was not killed by a test assertion")
        print("client mutations rejected={}/{}".format(len(mutations), len(mutations)), flush=True)



class ObservedStore(S3Store):
    """Observe actual lost PUT replies and inject one follow-on read-back outage."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.lost_reply = False
        self.interrupt_readback = False
        self.read_failures = 0

    def _request(self, method, *args, **kwargs):
        if method == "GET" and self.read_failures:
            self.read_failures -= 1
            raise StoreError("injected read-back outage")
        try:
            return super()._request(method, *args, **kwargs)
        except StoreError:
            if method == "PUT":
                self.lost_reply = True
                if self.interrupt_readback:
                    self.read_failures = 3
                    self.interrupt_readback = False
            raise


def resolve(client, operation):
    """No new save on retry: retain exactly the save carried by Undecided."""
    undecided = retries = 0
    for _ in range(32):
        try:
            return operation(), undecided, retries
        except (Undecided, AccessDenied) as error:
            undecided += 1
            retries += 1
            save = error.save
            operation = lambda: client.retry(save)
    raise RuntimeError("save stayed undecided after 32 attempts")


def races(endpoint, bucket, rounds, lossy, control_endpoint=None):
    recovered = undecided = retries = 0
    control = S3Store(control_endpoint or endpoint, bucket, lambda: ("testkey", "testsecret", None), read_timeout=30)
    control.probe()
    quoted = control._quoted
    for kind in ("create", "replace"):
        for number in range(rounds):
            key = "race/" + uuid.uuid4().hex
            previous = (resolve(control, lambda: control.create(key, uuid.uuid4().hex.encode()))[0]
                        if kind == "replace" else None)
            assert previous is None or isinstance(previous, Written)
            gate = threading.Barrier(24)

            def one(_):
                client = ObservedStore(endpoint, bucket, lambda: ("testkey", "testsecret", None), read_timeout=30)
                client._quoted = quoted
                client.interrupt_readback = lossy
                body = uuid.uuid4().hex.encode()
                gate.wait()
                operation = (lambda: client.create(key, body)) if previous is None else (
                    lambda: client.replace(key, body, previous.etag))
                answer, pending, repeated = resolve(client, operation)
                return body, answer, client.lost_reply, pending, repeated

            with ThreadPoolExecutor(max_workers=24) as pool:
                answers = list(pool.map(one, range(24)))
            winners = [(body, answer) for body, answer, _, _, _ in answers if isinstance(answer, Written)]
            assert len(winners) == 1, "race did not have exactly one known winner"
            assert all(isinstance(answer, Written) or answer == LOST for _, answer, _, _, _ in answers)
            stored = control.get(key)
            assert (stored.body, stored.etag) == (winners[0][0], winners[0][1].etag)
            recovered += sum(isinstance(answer, Written) and lost for _, answer, lost, _, _ in answers)
            undecided += sum(pending for _, _, _, pending, _ in answers)
            retries += sum(repeated for _, _, _, _, repeated in answers)
            if number % 50 == 49:
                print("{} {}: {} rounds passed".format("lossy" if lossy else "direct", kind, number + 1), flush=True)
    if lossy:
        assert recovered > 0, "no written-but-answer-lost winner was exercised"
        assert undecided > 0 and retries > 0, "undecided/retry path was not exercised"
    print("{}: {} races; recovered winners={}; undecided={}; retries={}".format(
        "lossy" if lossy else "direct", rounds * 2, recovered, undecided, retries), flush=True)


def run_inside(rounds):
    endpoint = "http://127.0.0.1:8000"
    bucket = "ferry-client-test-" + uuid.uuid4().hex
    setup = S3Store(endpoint, bucket, lambda: ("testkey", "testsecret", None))
    for _ in range(120):
        try:
            if setup._request("PUT", "")[0] == 200:
                break
        except StoreError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("Ceph did not become ready")
    subprocess.run(["ceph", "--version"], check=True)
    # Observe real RGW authentication errors without printing response bodies.
    for label, credentials in (
            ("unknown-access-key", lambda: ("unknown-key", "unknown-secret", None)),
            ("bad-session-token", lambda: ("testkey", "testsecret", "bad-token"))):
        diagnostic = S3Store(endpoint, bucket, credentials)
        status, _, body = diagnostic._request("PUT", "diagnostic/" + uuid.uuid4().hex, b"diagnostic")
        try:
            import xml.etree.ElementTree as ET
            code = ET.fromstring(body).findtext("Code")
        except ET.ParseError:
            code = None
        print("RGW {}: status={} code={}".format(label, status, code), flush=True)
    races(endpoint, bucket, rounds, False)
    # Python 3.9 has not yet made socket.timeout an alias of TimeoutError.
    # Supply the old name in the harness namespace without changing its file.
    proxy_bootstrap = '''import runpy
import socket
runpy.run_path("/lab/lossy_proxy.py", run_name="__main__",
               init_globals={"TimeoutError": socket.timeout})
'''
    proxy = subprocess.Popen([sys.executable, "-c", proxy_bootstrap, "8002", "8000"])
    try:
        time.sleep(1)
        assert proxy.poll() is None, "proxy failed to start"
        races("http://127.0.0.1:8002", bucket, rounds, True, endpoint)
    finally:
        proxy.terminate()
        proxy.wait(timeout=10)


def run_ceph(harness, rounds, ceph_version):
    start = (harness / "start-ceph.sh").resolve(strict=True)
    proxy = (harness / "lossy_proxy.py").resolve(strict=True)
    name = "ferry-s3-client-" + uuid.uuid4().hex[:10]
    with ExitStack() as cleanup:
        # Register cleanup first: a partially successful Docker run still needs removal.
        cleanup.callback(subprocess.run, ["docker", "rm", "--force", name],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["docker", "run", "--detach", "--name", name,
                        "--volume", "{}:/start-ceph.sh:ro".format(start), "--entrypoint", "bash",
                        "quay.io/ceph/ceph:" + ceph_version, "/start-ceph.sh"], check=True)
        subprocess.run(["docker", "exec", name, "mkdir", "--parents", "/src/ferry", "/lab/deploy/local"], check=True)
        for source, target in ((ROOT / "src/ferry/s3store.py", "/src/ferry/s3store.py"),
                               (Path(__file__).resolve(), "/lab/deploy/local/s3-client-lab.py"),
                               (proxy, "/lab/lossy_proxy.py")):
            subprocess.run(["docker", "cp", str(source), name + ":" + target], check=True)
        subprocess.run(["docker", "exec", name, "python3", "--version"], check=True)
        subprocess.run(["docker", "exec", name, "python3", "-m", "py_compile",
                        "/src/ferry/s3store.py", "/lab/deploy/local/s3-client-lab.py"], check=True)
        subprocess.run(["docker", "exec", "--env", "PYTHONPATH=/src", name, "python3",
                        "/lab/deploy/local/s3-client-lab.py", "--inside", "--rounds", str(rounds)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ceph", action="store_true")
    parser.add_argument("--ceph-version", default="v20.2.4")
    parser.add_argument("--rounds", type=int, default=200)
    parser.add_argument("--mutations", action="store_true")
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.mutations:
        run_mutations()
    elif args.inside and args.rounds > 0:
        run_inside(args.rounds)
    elif args.ceph and args.rounds > 0:
        run_ceph(Path(__file__).resolve().parent / "s3", args.rounds, args.ceph_version)
    else:
        parser.error("give --ceph or --mutations")


if __name__ == "__main__":
    main()
