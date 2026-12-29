#!/usr/bin/env python3
"""Check bucket refusal and concurrent ownership limits.

Why: sequential conditions can work while simultaneous conditional PUTs all win.
Who: developers with Docker and local Ceph/Python 3.13 images.
Usage: PYTHONPATH=src python deploy/local/s3/versioning-lab.py --ceph-version v20.2.4
Changes: owns and removes one disposable Ceph container, creates throwaway data
there, and runs a Python sidecar on its network (no published-port races).
The deliberately bypassed policy/probe in the fault experiment is test-only.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import random
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid

from ferry.s3state import Fenced, S3State, UnsafeStateBucket
from ferry.s3store import S3Store, StoreError

ROOT = Path(__file__).resolve().parents[3]
CONFIG = '<VersioningConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Status>{}</Status></VersioningConfiguration>'


class ScopedStore(S3Store):
    def __init__(self, bucket, scope=""):
        super().__init__("http://127.0.0.1:8000", bucket,
                         lambda: ("testkey", "testsecret", None))
        self.scope = scope

    def _request(self, method, key, *args, **kwargs):
        return super()._request(method, self.scope + key if key else key, *args, **kwargs)


def create_bucket(bucket, locked=False):
    store = ScopedStore(bucket)
    headers = {"x-amz-bucket-object-lock-enabled": "true"} if locked else {}
    assert store._request("PUT", "", headers=headers)[0] == 200
    return store


def versioning(store, status):
    assert store._request("PUT", "", CONFIG.format(status).encode(), query={"versioning": ""})[0] == 200


def database(directory, name):
    path = str(Path(directory) / (name + ".sqlite"))
    with sqlite3.connect(path) as connection:
        connection.execute("create table if not exists running (id integer primary key)")
    return path


def parallel(functions):
    barrier = threading.Barrier(len(functions))
    def run(function):
        barrier.wait(10)
        return function()
    with ThreadPoolExecutor(max_workers=len(functions)) as pool:
        return list(pool.map(run, functions))


def claims(nodes, paths):
    def claim(node, path):
        try:
            return node.acquire(path)
        except Fenced:
            return False
    return parallel([lambda node=node, path=path: claim(node, path)
                     for node, path in zip(nodes, paths)])


def refusal(bucket, directory):
    nodes = [S3State(ScopedStore(bucket)) for _ in range(2)]
    def refuse(index):
        try:
            nodes[index].acquire(database(directory, bucket + str(index)))
        except UnsafeStateBucket:
            return True
        return False
    assert parallel([lambda: refuse(0), lambda: refuse(1)]) == [True, True]
    assert all(not node.may_start() for node in nodes)
    print(bucket + ": both candidates refused", flush=True)


def rounds(bucket, directory, count, form, bypass=False):
    rng = random.Random(28601228)
    results = Counter()
    for number in range(count):
        stores = [ScopedStore(bucket, str(number) + "/") for _ in range(2)]
        paths = [database(directory, f"{bucket}-{number}-{index}") for index in range(2)]
        nodes = [S3State(store) for store in stores]
        for node in nodes:
            node.store._quoted = form
            node._probed = True  # One real bucket-level probe precedes this loop.
            if bypass:
                node._check_state_bucket = lambda: None
                node._versioning_at = float("inf")  # Explicit between-looks fault experiment.
        if bypass:
            # Populate fixtures directly: production setup correctly refuses.
            for key, body in (("state", nodes[0]._body(Path(directory, "snapshot").read_bytes())),
                              ("lease", nodes[0]._body(released=True))):
                assert stores[0]._request("PUT", key, body)[0] == 200
        else:
            nodes[0].initialize(paths[0])
        acquired = claims(nodes, paths)
        results["owners-" + str(sum(acquired))] += 1
        if not bypass:
            assert sum(acquired) == 1, (number, acquired)
            continue
        gap = rng.uniform(.005, .200)
        def running(index):
            if not acquired[index]:
                return False
            time.sleep(index * gap)
            with sqlite3.connect(paths[index]) as connection:
                connection.execute("insert into running values (?)", (number,))
            try:
                receipt = nodes[index].save(paths[index])
                return nodes[index].may_start_apply(receipt)
            except Fenced:
                return False
        admitted = parallel([lambda: running(0), lambda: running(1)])
        results["apply-" + str(sum(admitted))] += 1
    print(f"{bucket}: rounds={count} seed=28601228 gap=5..200ms {dict(results)}", flush=True)
    return results


def inside(arguments):
    with tempfile.TemporaryDirectory(prefix="versioning-") as directory:
        deadline = time.monotonic() + 120
        while True:
            try:
                plain = create_bucket("plain")
                break
            except StoreError:
                assert time.monotonic() < deadline, "gateway startup timed out"
                time.sleep(1)
        plain.probe()
        versioned = create_bucket("versioned")
        versioning(versioned, "Enabled")
        create_bucket("locked", locked=True)
        suspended = create_bucket("suspended")
        versioning(suspended, "Enabled")
        versioning(suspended, "Suspended")
        for bucket in ("versioned", "locked", "suspended"):
            refusal(bucket, directory)
        for control in (versioned, ScopedStore("locked")):
            # Reported, not asserted: a race can happen to have one winner every time. What refuses
            # such a bucket is its setting, which `refusal` above has checked.
            try:
                control.probe()
            except StoreError as error:
                print(f"concurrent probe {control.versioning()}: refused ({type(error).__name__})", flush=True)
            else:
                print(f"concurrent probe {control.versioning()}: passed by chance", flush=True)
        rounds("plain", directory, arguments.rounds, plain._quoted)
        if arguments.ceph_version != "v19.2.3":
            source = database(directory, "source")
            with sqlite3.connect(source) as connection:
                Path(directory, "snapshot").write_bytes(connection.serialize())
            rounds("versioned", directory, arguments.rounds, plain._quoted, bypass=True)
    print("versioning policy lab: PASS", flush=True)


def host(arguments):
    name = "ferry-versioning-" + uuid.uuid4().hex[:10]
    try:
        subprocess.run(["docker", "run", "--detach", "--name", name, "--entrypoint", "bash",
                        "--volume", str(ROOT / "deploy/local/s3/start-ceph.sh") + ":/start-ceph.sh:ro",
                        "quay.io/ceph/ceph:" + arguments.ceph_version, "/start-ceph.sh"], check=True,
                       stdout=subprocess.DEVNULL)
        subprocess.run(["docker", "exec", name, "ceph", "--version"], check=True)
        subprocess.run(["docker", "run", "--rm", "--network", "container:" + name,
                        "--volume", str(ROOT / "src") + ":/src:ro",
                        "--volume", str(Path(__file__).resolve()) + ":/lab/deploy/local/s3/versioning-lab.py:ro",
                        "--env", "PYTHONPATH=/src", "python:3.13-slim", "python",
                        "/lab/deploy/local/s3/versioning-lab.py", "--inside", "--ceph-version", arguments.ceph_version,
                        "--rounds", str(arguments.rounds)], check=True)
    finally:
        subprocess.run(["docker", "rm", "--force", name], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ceph-version", default="v20.2.4")
    parser.add_argument("--rounds", type=int, default=100)
    parser.add_argument("--inside", action="store_true")
    arguments = parser.parse_args()
    inside(arguments) if arguments.inside else host(arguments)


if __name__ == "__main__":
    main()
