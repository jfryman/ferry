"""Deterministic S3 wire adapter for the real client and ownership models.

No network, sleeping retries or duplicate client algorithm: only HTTP conditions
and atomic backend objects are simulated. Models control gateway form changes.
"""
from ferry.s3store import LOST, S3Store, Save, StoreError
from test_s3state import FakeS3


class FormS3(S3Store):
    _backend_fields = {"away", "fault", "versioned", "ignore_conditions", "objects",
                       "ids", "writes", "late", "history", "sequence", "modern_versions"}

    def __init__(self):
        self.backend = FakeS3()
        self.form = False
        self.form_rules = {}
        self.reject_status = 412
        self.gateway_cycle = None
        self.gateway_answers = 0
        self.requests = []
        self.hide_probe_metadata = False
        super().__init__("http://model.invalid", "model", lambda: ("test", "test", None))

    def __getattr__(self, name):
        if name in self._backend_fields:
            return getattr(self.backend, name)
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if name in self._backend_fields:
            setattr(self.backend, name, value)
        else:
            super().__setattr__(name, value)

    def _read(self, key, query=None):
        # Read retry delays have no meaning on the scheduler's controlled clock.
        return self._request("GET", key, query=query)

    def versioning(self):
        return self.backend.versioning()

    def _race_conditions(self, quoted, prefix):
        # This adapter is atomic by construction; actual concurrent transport
        # proofs are exercised separately, not on the single-step scheduler.
        pass

    def _request(self, method, key, body=b"", headers=None, query=None):
        headers = headers or {}
        self.requests.append((method, key, body, dict(headers)))
        if self.backend.away:
            raise StoreError("model unavailable")
        if self.gateway_cycle:
            self.form = self.gateway_cycle[(self.gateway_answers // 2) % len(self.gateway_cycle)]
            self.gateway_answers += 1
        if method == "GET":
            value = self.backend.get(key)
            if value is None:
                return 404, {}, b""
            metadata = {} if self.hide_probe_metadata and key.startswith(".ferry-probe/") else {
                "x-amz-meta-ferry-save-id": self.backend.ids[key]}
            return 200, dict(metadata, etag=value.etag), value.body
        assert method == "PUT"
        match = headers.get("if-match")
        ignore = False
        if match is None:
            assert headers.get("if-none-match") == "*"
            condition = ("create", None)
        else:
            quoted = match.startswith('"') and match.endswith('"')
            rule = self.form_rules.get(quoted, "check" if quoted == self.form else "reject")
            if rule == "reject":
                return self.reject_status, {}, b""
            ignore = rule == "ignore"
            condition = ("replace", match.strip('"'))
        previous = self.backend.ignore_conditions
        self.backend.ignore_conditions = previous or ignore
        self.backend.sequence += 1
        try:
            result = self.backend._send(Save(key, body, condition, headers["x-amz-meta-ferry-save-id"]))
        finally:
            self.backend.ignore_conditions = previous
        return (412, {}, b"") if result == LOST else (200, {"etag": result.etag}, b"")

    def versions(self, key):
        return self.backend.versions(key)

    def object_lock(self):
        return self.backend.object_lock()

    def land(self):
        self.backend.land()
