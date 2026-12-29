"""Bucket policy replies and genuinely concurrent conditional-write probes."""
import hashlib
import threading

import pytest

from ferry.s3store import (AccessDenied, BucketMissing, ConditionsNotEnforced,
                           S3Store, StoreError, Unreachable)


def client():
    return S3Store("http://model.invalid", "state", lambda: ("test", "test", None))


@pytest.mark.parametrize(("body", "expected"), [
    (b'<VersioningConfiguration/>', "off"),
    (b'<VersioningConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Status>Enabled</Status></VersioningConfiguration>', "enabled"),
    (b'<VersioningConfiguration><Status>Suspended</Status></VersioningConfiguration>', "suspended"),
])
def test_versioning_values(monkeypatch, body, expected):
    store = client()
    calls = []
    def read(key, query=None):
        calls.append((key, query))
        return 200, {}, body
    monkeypatch.setattr(store, "_read", read)
    assert store.versioning() == expected
    assert calls == [("", {"versioning": ""})]


@pytest.mark.parametrize("body", [b'broken', b'<Other/>', b'<VersioningConfiguration><Status/></VersioningConfiguration>',
    b'<VersioningConfiguration><Status>Unknown</Status></VersioningConfiguration>',
    b'<VersioningConfiguration><Status>Enabled</Status><Status>Suspended</Status></VersioningConfiguration>'])
def test_versioning_never_guesses_off(monkeypatch, body):
    store = client()
    monkeypatch.setattr(store, "_read", lambda *args, **kwargs: (200, {}, body))
    with pytest.raises(StoreError, match="response invalid"):
        store.versioning()


@pytest.mark.parametrize(("status", "code", "error"), [(403, "AccessDenied", AccessDenied),
    (404, "NoSuchBucket", BucketMissing)])
def test_versioning_distinct_refusals(monkeypatch, status, code, error):
    store = client()
    body = f'<Error><Code>{code}</Code><Message>secret</Message></Error>'.encode()
    monkeypatch.setattr(store, "_read", lambda *args, **kwargs: (status, {}, body))
    with pytest.raises(error) as caught:
        store.versioning()
    assert caught.value.code == code
    assert "secret" not in str(caught.value)


class ConcurrentStore(S3Store):
    """Atomic normal PUTs; selected race admits every overlapping condition."""
    def __init__(self, fault=None):
        super().__init__("http://model.invalid", "state", lambda: ("test", "test", None))
        self.objects = {}
        self.lock = threading.Lock()
        self.barriers = {}
        self.racing = False
        self.fault = fault
        self.race_puts = 0

    def _race_conditions(self, quoted, prefix):
        self.racing = True
        return super()._race_conditions(quoted, prefix)

    def _request(self, method, key, body=b"", headers=None, query=None):
        with self.lock:
            old = self.objects.get(key)
            if method == "GET":
                return (200, {"etag": old[1], "x-amz-meta-ferry-save-id": old[2]}, old[0]) if old else (404, {}, b"")
            kind = "if-match" if "if-match" in headers else "if-none-match"
            if self.racing:
                self.race_puts += 1
            if self.racing and self.fault == kind:
                barrier = self.barriers.setdefault((key, kind), threading.Barrier(8))
            else:
                barrier = None
            accepted = ((kind == "if-none-match" and old is None) or
                        (kind == "if-match" and old and headers[kind].strip('"') == old[1]))
            if barrier is None:
                return self.commit(key, body, headers, accepted)
        # Admit before any commit, matching the observed Ceph concurrent fault.
        barrier.wait(5)
        with self.lock:
            return self.commit(key, body, headers, accepted)

    def commit(self, key, body, headers, accepted):
        if not accepted:
            return 412, {}, b""
        etag = hashlib.md5(body).hexdigest()
        self.objects[key] = body, etag, headers["x-amz-meta-ferry-save-id"]
        return 200, {"etag": etag}, b""


def test_probe_runs_five_eight_way_create_and_replace_races():
    store = ConcurrentStore()
    store.probe()
    assert store.race_puts == 80
    assert store._quoted is True


@pytest.mark.parametrize("fault", ["if-none-match", "if-match"])
def test_probe_refuses_concurrent_only_fault(fault):
    store = ConcurrentStore(fault)
    with pytest.raises(ConditionsNotEnforced, match="concurrent " + fault):
        store.probe()
    assert store._quoted is None


def test_unreachable_probe_has_distinct_error(monkeypatch):
    store = client()
    def unreachable(*args, **kwargs):
        raise Unreachable("S3 endpoint unreachable")
    monkeypatch.setattr(store, "_request", unreachable)
    with pytest.raises(Unreachable):
        store.probe()


def test_probe_read_denial_is_access_denied_not_broken_conditions(monkeypatch):
    store = ConcurrentStore()
    original = store._request
    def request(method, *args, **kwargs):
        if method == "GET":
            return 403, {}, b'<Error><Code>AccessDenied</Code><Message>secret</Message></Error>'
        return original(method, *args, **kwargs)
    monkeypatch.setattr(store, "_request", request)
    with pytest.raises(AccessDenied) as caught:
        store.probe()
    assert caught.value.status == 403
    assert caught.value.code == "AccessDenied"
    assert caught.value.save is not None
    assert "secret" not in str(caught.value)
