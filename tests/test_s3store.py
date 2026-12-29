"""S3 transport contract, including servers that lie or lose write replies."""
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import ssl
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from ferry.s3store import AccessDenied, LOST, S3Store, StoreError, Undecided, WriteRefused, Written, sign


@contextmanager
def server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, status, body=b"", headers=None, truncated=False):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body) + int(truncated)))
            for name, value in (headers or {}).items():
                if "\r" in name or "\n" in name or "\r" in value or "\n" in value:
                    raise ValueError("invalid test response header")
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def do_PUT(self):
            with state["write_lock"]:
                self.put_object()

        def put_object(self):
            state["auth"].append(dict(self.headers))
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state["put_requests"].append((body, self.headers.get("x-amz-meta-ferry-save-id"),
                                           self.headers.get("If-Match"), self.headers.get("If-None-Match")))
            mode = state["modes"].pop(0) if state["modes"] else "normal"
            if isinstance(mode, tuple):
                return self.answer(*mode)
            if isinstance(mode, int):
                return self.answer(mode)
            if mode == "before":
                self.close_connection = True
                return
            if mode == "timeout":
                time.sleep(1.5)  # longer than the client waits; that wait is long enough for a busy CI machine
                self.close_connection = True
                return
            if mode == "5xx-before":
                return self.answer(503)
            old = state["objects"].get(self.path)
            match = self.headers.get("If-Match")
            refuse = bool(old and self.headers.get("If-None-Match") == "*")
            expected = old[1] if old else "missing"
            if state["quoted"] is None and match is not None:
                return self.answer(412)
            if state["quoted"]:
                expected = '"' + expected + '"'
            if match is not None and match != expected and not state["ignore_match"]:
                refuse = True
            if state["ignore_create"]:
                refuse = False
            if refuse:
                return self.answer(state["conflict"])
            etag = hashlib.md5(body).hexdigest()
            save_id = self.headers.get("x-amz-meta-ferry-save-id")
            state["ids"].append(save_id)
            if mode == "earlier":
                # An earlier save from this same client arrives instead of this one.
                body, etag, save_id = state["earlier"]
            if mode == "5xx-late":
                state["pending"] = self.path, (body, etag, save_id)
                return self.answer(503)
            state["objects"][self.path] = body, etag, save_id
            if mode in ("after", "earlier"):
                self.close_connection = True
                return
            status = {"own412": 412, "5xx": 503}.get(mode, 200)
            self.answer(status, headers={"ETag": '"' + etag + '"'}, truncated=mode == "truncated")

        def do_GET(self):
            state["auth"].append(dict(self.headers))
            state["get_calls"] += 1
            if state["late_ready"]:
                path, obj = state.pop("pending")
                state["objects"][path] = obj
                state["late_ready"] = False
            mode = state["get_modes"].pop(0) if state["get_modes"] else "normal"
            if mode == "drop":
                self.close_connection = True
                return
            if isinstance(mode, tuple):
                return self.answer(*mode)
            if isinstance(mode, int):
                return self.answer(mode)
            if state["get_fail"]:
                return self.answer(503)
            if "list-type=" in self.path:
                query = parse_qs(urlsplit(self.path).query)
                state["queries"].append(query)
                second = "continuation-token" in query
                page = ('<IsTruncated>false</IsTruncated><Contents><Key>p/2</Key></Contents>'
                        if second else '<IsTruncated>true</IsTruncated><Contents><Key>p/1</Key>'
                        '</Contents><NextContinuationToken>a+/=</NextContinuationToken>')
                return self.answer(200, ('<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                                         + page + '</ListBucketResult>').encode())
            obj = state["objects"].get(self.path)
            if obj is None:
                return self.answer(404)
            body, etag, save_id = obj
            self.answer(200, body, {"ETag": '"' + etag + '"',
                                   "x-amz-meta-ferry-save-id": save_id}, state["truncated"])

    state = dict(auth=[], objects={}, modes=[], ids=[], quoted=False, ignore_match=False,
                 ignore_create=False, conflict=412, get_fail=False, truncated=False, queries=[],
                 get_modes=[], get_calls=0, put_requests=[], late_ready=False)
    state["write_lock"] = threading.Lock()
    class TestServer(ThreadingHTTPServer):
        request_queue_size = 64
    httpd = TestServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    client = S3Store(f"http://127.0.0.1:{httpd.server_port}", "test", lambda: ("access", "secret", None),
                     read_timeout=1.0)
    client._quoted = False  # Transport fixtures bypass the separately tested public probe gate.
    try:
        yield client, state, httpd
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


def test_create_get_replace_and_stale_refusal():
    with server() as (client, state, _):
        assert client.get("missing") is None
        client._quoted = None
        with pytest.raises(StoreError, match="probe required"):
            client.replace("k", b"x", "x")
        client.probe()
        first = client.create("k", b"one")
        assert isinstance(first, Written)
        assert client.create("k", b"two") == LOST
        second = client.replace("k", b"two", first.etag)
        assert isinstance(second, Written)
        assert second.etag != first.etag
        assert client.replace("k", b"three", first.etag) == LOST
        assert client.get("k").body == b"two"
        assert not hasattr(client, "delete")


@pytest.mark.parametrize("quoted", [True, False])
def test_probe_forms(quoted):
    with server() as (client, state, _):
        state["quoted"] = quoted
        client.probe()
        assert client._quoted is quoted


@pytest.mark.parametrize("fault", ["ignore_match", "ignore_create"])
def test_probe_rejects_unsafe_server(fault):
    with server() as (client, state, _):
        state[fault] = True
        with pytest.raises(StoreError, match="probe failed"):
            client.probe()
        assert client._quoted is None
        # The race proof must not mask an incomplete sequential proof during
        # a later form switch, which does not repeat the full probe.
        with pytest.raises(StoreError):
            client._prove_match(False)


@pytest.mark.parametrize("mode", ["after", "own412", "5xx", "truncated"])
def test_own_success_resolved_by_save_id(mode):
    with server() as (client, state, _):
        state["modes"] = [mode]
        assert isinstance(client.create("secret-key", b"secret-body"), Written)
        assert client.get("secret-key").body == b"secret-body"


@pytest.mark.parametrize("mode", ["before", "timeout", "5xx-before"])
def test_no_answer_before_write_is_undecided(mode):
    with server() as (client, state, _):
        state["modes"] = [mode]
        with pytest.raises(Undecided):
            client.create("k", b"body")


def test_readback_failure_is_undecided_even_for_412():
    with server() as (client, state, _):
        client.create("k", b"one")
        state["get_fail"] = True
        with pytest.raises(Undecided):
            client.create("k", b"two")


def test_earlier_own_save_cannot_confirm_current_save():
    with server() as (client, state, _):
        client.create("k", b"same body")
        state["earlier"] = state["objects"]["/test/k"]
        state["objects"].clear()
        state["modes"] = ["earlier"]
        with pytest.raises(Undecided):
            client.create("k", b"same body")
        assert len(set(state["ids"])) == 2


@pytest.mark.parametrize("status", [409, 412])
def test_conflicts_are_lost_only_after_readback(status):
    with server() as (client, state, _):
        client.create("k", b"one")
        state["conflict"] = status
        assert client.create("k", b"two") == LOST


def test_truncated_get_and_write_readback():
    with server() as (client, state, _):
        client.create("k", b"one")
        state["truncated"] = True
        with pytest.raises(StoreError):
            client.get("k")
        with pytest.raises(Undecided):
            client.create("k", b"two")


def test_pagination_and_encoded_token():
    with server() as (client, state, _):
        assert client.list("p/") == ["p/1", "p/2"]
        assert state["queries"][1]["continuation-token"] == ["a+/="]
        assert state["queries"][0]["prefix"] == ["p/"]


@pytest.mark.parametrize("method,path,query,extra,body,signature", [
    pytest.param("GET", "/test.txt", "", {"range": "bytes=0-9"}, b"",
                 "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
                 id="AWS-GET-Object"),
    pytest.param("PUT", "/test%24file.text", "",
                 {"Date": "Fri, 24 May 2013 00:00:00 GMT", "x-amz-storage-class": "REDUCED_REDUNDANCY"},
                 b"Welcome to Amazon S3.",
                 "98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd",
                 id="AWS-PUT-Object"),
    pytest.param("GET", "/", "lifecycle=", {}, b"",
                 "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543",
                 id="AWS-GET-Bucket-Lifecycle"),
    pytest.param("GET", "/", "max-keys=2&prefix=J", {}, b"",
                 "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
                 id="AWS-List-Objects"),
])
def test_aws_published_s3_sigv4_vectors(method, path, query, extra, body, signature):
    # AWS S3 API, "Signature Calculations for the Authorization Header":
    # https://docs.aws.amazon.com/AmazonS3/latest/API/sig-v4-header-based-auth.html
    # Also published as SignGetObject/SignPutObject/SignGetBucketLifecycle/SignListObjects:
    # https://github.com/ytsaurus/ytsaurus/blob/34bdabf0a13827425a32fa3dc2745865e3edf0d8/yt/yt/library/s3/unittests/http_ut.cpp
    headers = sign(method, path, query, {"host": "examplebucket.s3.amazonaws.com", **extra},
                   body, "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                   "us-east-1", "20130524T000000Z")
    assert headers["x-amz-content-sha256"] == hashlib.sha256(body).hexdigest()
    assert headers["authorization"].split("Signature=")[1] == signature


def test_default_https_virtual_host_and_safe_errors(tmp_path):
    client = S3Store("s3.example.com", "bucket", lambda: ("access", "secret", None), virtual_hosted=True)
    assert client.tls and client.host == "bucket.s3.example.com" and client.base == "/"
    with pytest.raises(StoreError, match="CA configuration failed"):
        S3Store("https://example.com", "bucket", lambda: ("access", "secret", None), ca_file=str(tmp_path / "absent"))


def test_no_redirects_or_sensitive_error_text():
    with server() as (client, state, _):
        original = client._request
        client._request = lambda *a, **kw: (307, {"Location": "https://example.com"}, b"secret-body")
        with pytest.raises(StoreError) as failure:
            client.create("secret-key", b"secret-body")
        assert str(failure.value) == "S3 write outcome undecided"
        client._request = original


def test_wrong_ca_tls_handshake(tmp_path):
    from datetime import datetime, timedelta, timezone
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    def certificate(name):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
                .sign(key, hashes.SHA256()))
        return key, cert

    key, cert = certificate("localhost")
    _, other = certificate("other")
    cert_path, key_path, other_path = [tmp_path / n for n in ("cert", "key", "other")]
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
    other_path.write_bytes(other.public_bytes(serialization.Encoding.PEM))
    with server() as (_, state, httpd):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert_path, key_path)
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
        client = S3Store(f"https://localhost:{httpd.server_port}", "test", lambda: ("access", "secret", None),
                         ca_file=str(other_path))
        with pytest.raises(StoreError, match="read retries exhausted"):
            client.get("sensitive-key")


def test_retry_retains_save_after_lost_reply_and_failed_readback(monkeypatch):
    with server() as (client, state, _):
        state["modes"] = ["after"]
        state["get_fail"] = True
        with pytest.raises(Undecided) as failure:
            client.create("private-key", b"private-body")
        save = failure.value.save
        assert state["objects"]["/test/private-key"][2] == save.save_id
        assert state["get_calls"] == 3
        assert "private" not in repr(failure.value) + repr(save)
        state["get_fail"] = False
        original_id = save.save_id
        monkeypatch.setattr("ferry.s3store.uuid.uuid4", lambda: pytest.fail("retry allocated a new id"))
        answer = client.retry(save)
        assert isinstance(answer, Written)
        assert answer.etag == client.get("private-key").etag
        assert save.save_id == original_id
        assert len(state["put_requests"]) == 1, "read-back must precede a repeated PUT"


def test_retry_when_someone_else_won_is_lost():
    with server() as (client, state, _):
        state["modes"] = ["before"]
        with pytest.raises(Undecided) as failure:
            client.create("k", b"one")
        save = failure.value.save
        assert isinstance(client.create("k", b"someone else"), Written)
        assert client.retry(save) == LOST
        assert state["put_requests"][-1] == state["put_requests"][0]
        assert client.get("k").body == b"someone else"


def test_retry_sends_original_replace_condition_and_id():
    with server() as (client, state, _):
        client.probe()
        first = client.create("k", b"initial")
        state["modes"] = ["before"]
        with pytest.raises(Undecided) as failure:
            client.replace("k", b"next", first.etag)
        original = state["put_requests"][-1]
        assert isinstance(client.retry(failure.value.save), Written)
        assert state["put_requests"][-1] == original
        assert client.get("k").body == b"next"


def test_retry_read_failure_retains_same_save_without_sending_again():
    with server() as (client, state, _):
        state["modes"] = ["before"]
        with pytest.raises(Undecided) as first:
            client.create("k", b"one")
        state["get_fail"] = True
        with pytest.raises(Undecided) as second:
            client.retry(first.value.save)
        assert second.value.save is first.value.save
        assert len(state["put_requests"]) == 1


def test_5xx_write_lands_late_and_retry_recognizes_it():
    with server() as (client, state, _):
        state["modes"] = ["5xx-late"]
        with pytest.raises(Undecided) as failure:
            client.create("k", b"late")
        assert client.get("k") is None
        state["late_ready"] = True
        assert isinstance(client.retry(failure.value.save), Written)
        assert client.get("k").body == b"late"
        assert len(state["put_requests"]) == 1


def test_retry_412_after_first_read_missed_late_own_write(monkeypatch):
    with server() as (client, state, _):
        state["modes"] = ["5xx-late"]
        with pytest.raises(Undecided) as failure:
            client.create("k", b"late")
        original_get = client._get

        def observe_then_land(key):
            observed = original_get(key)
            path, obj = state.pop("pending")
            state["objects"][path] = obj
            monkeypatch.setattr(client, "_get", original_get)
            return observed

        monkeypatch.setattr(client, "_get", observe_then_land)
        assert isinstance(client.retry(failure.value.save), Written)
        assert state["put_requests"][0] == state["put_requests"][1]


@pytest.mark.parametrize("operation", ["get", "list"])
@pytest.mark.parametrize("fault", ["drop", 503])
def test_reads_retry_transport_and_5xx(operation, fault):
    with server() as (client, state, _):
        client.create("k", b"one")
        state["get_modes"] = [fault, fault]
        answer = getattr(client, operation)("k" if operation == "get" else "p/")
        assert answer.body == b"one" if operation == "get" else answer == ["p/1", "p/2"]
        assert state["get_calls"] == (3 if operation == "get" else 4)


@pytest.mark.parametrize("operation", ["get", "list"])
def test_reads_do_not_retry_403(operation):
    with server() as (client, state, _):
        state["get_modes"] = [403]
        with pytest.raises(StoreError):
            getattr(client, operation)("k")
        assert state["get_calls"] == 1


def test_readback_retries_without_repeating_write():
    with server() as (client, state, _):
        state["modes"] = ["after"]
        state["get_modes"] = ["drop", 503]
        assert isinstance(client.create("k", b"one"), Written)
        assert state["get_calls"] == 3
        assert len(state["put_requests"]) == 1


@pytest.mark.parametrize("operation", ["create", "replace"])
def test_expired_credentials_403_never_written_or_lost(operation):
    with server() as (client, state, _):
        client.probe()
        state["modes"] = [403]
        before_put, before_get = len(state["put_requests"]), state["get_calls"]
        with pytest.raises(StoreError, match="S3 access denied") as failure:
            if operation == "create":
                client.create("k", b"one")
            else:
                client.replace("k", b"one", "0" * 32)
        assert isinstance(failure.value, AccessDenied)
        assert len(state["put_requests"]) == before_put + 1
        assert state["get_calls"] == before_get


def test_expired_credentials_while_reconciling_preserve_uncertainty():
    with server() as (client, state, _):
        state["modes"] = ["before"]
        with pytest.raises(Undecided) as first:
            client.create("k", b"one")
        state["get_modes"] = [403]
        before_get = state["get_calls"]
        with pytest.raises(AccessDenied) as second:
            client.retry(first.value.save)
        # A typed read denial must retain the unresolved write's identity and
        # must not silently repeat its PUT without a successful reconciliation.
        assert second.value.save is first.value.save
        assert second.value.status == 403
        assert len(state["put_requests"]) == 1
        assert state["get_calls"] == before_get + 1


@pytest.mark.parametrize("status", [409, 412])
@pytest.mark.parametrize("operation", ["create", "replace"])
@pytest.mark.parametrize("observed", ["absent", "unchanged", "other", "own"])
@pytest.mark.parametrize("quoted", [False, True])
def test_conflict_requires_readback_proof(status, operation, observed, quoted):
    from ferry.s3store import Save
    with server() as (client, state, _):
        condition = ("if-none-match", "*") if operation == "create" else (
            "if-match", "initial")
        save = Save("k", b"next", condition, "this-save")
        if observed != "absent":
            state["objects"]["/test/k"] = (b"old", "initial" if observed == "unchanged" else "new",
                                                "this-save" if observed == "own" else "other-save")
        state["modes"] = [status]
        if observed == "absent" or (observed == "unchanged" and operation == "replace"):
            with pytest.raises(Undecided) as error:
                client._send(save, quoted=quoted, switch=False)
            assert error.value.save is save
        elif observed == "own":
            answer = client._send(save, quoted=quoted, switch=False)
            assert isinstance(answer, Written) and answer.etag == '"new"'
        else:
            assert client._send(save, quoted=quoted, switch=False) == LOST
        assert state["get_calls"] == 1


def test_409_then_success_reuses_save_id():
    with server() as (client, state, _):
        state["modes"] = [409]
        with pytest.raises(Undecided) as error:
            client.create("k", b"one")
        assert isinstance(client.retry(error.value.save), Written)
        assert state["put_requests"][0] == state["put_requests"][1]


def test_probe_rejects_neither_form():
    with server() as (client, state, _):
        state["quoted"] = None
        with pytest.raises(StoreError, match="probe failed"):
            client.probe()
        assert client._quoted is None
        assert [request[2] for request in state["put_requests"] if request[2] is not None] == [
            '"' + hashlib.md5(b"probe-1").hexdigest() + '"', hashlib.md5(b"probe-1").hexdigest()]


@pytest.mark.parametrize("failure", [400, 403, "before"])
def test_probe_real_failure_does_not_fall_back(failure):
    with server() as (client, state, _):
        state["modes"] = ["normal", "normal", failure]
        with pytest.raises(StoreError):
            client.probe()
        assert len(state["put_requests"]) == 3
        assert client._quoted is None


def test_credentials_change_and_session_token_is_signed():
    with server() as (client, state, _):
        credentials = iter([("first", "secret-one", "token-one"), ("second", "secret-two", "token-two")])
        client.credentials = lambda: next(credentials)
        assert client.get("k") is None
        assert client.get("k") is None
        for headers, access, secret, token in zip(state["auth"], ["first", "second"],
                                                  ["secret-one", "secret-two"], ["token-one", "token-two"]):
            assert headers["x-amz-security-token"] == token
            assert "x-amz-security-token" in headers["authorization"].split("SignedHeaders=")[1].split(",")[0]
            expected = sign("GET", "/test/k", "", {"host": headers["host"], "x-amz-security-token": token},
                            b"", access, secret, "us-east-1", headers["x-amz-date"])
            assert headers["authorization"] == expected["authorization"]


def test_credentials_failure_before_first_send_is_sanitized_store_error():
    with server() as (client, state, _):
        def unavailable():
            raise RuntimeError("private credential text")
        client.credentials = unavailable
        with pytest.raises(StoreError, match="S3 credentials unavailable") as failure:
            client.create("k", b"one")
        assert not isinstance(failure.value, (Undecided, AccessDenied))
        assert failure.value.__context__ is None
        assert "private" not in str(failure.value)
        assert state["put_requests"] == [] and state["get_calls"] == 0


@pytest.mark.parametrize("fail_on", [1, 2])
def test_credentials_failure_in_retry_preserves_save(fail_on):
    with server() as (client, state, _):
        state["modes"] = ["before"]
        with pytest.raises(Undecided) as first:
            client.create("k", b"one")
        calls = []
        def credentials():
            calls.append(None)
            if len(calls) == fail_on:
                raise RuntimeError("private credential text")
            return "new", "new-secret", None
        client.credentials = credentials
        with pytest.raises(Undecided) as retry:
            client.retry(first.value.save)
        assert retry.value.save is first.value.save
        assert len(state["put_requests"]) == 1
        assert len(calls) == fail_on
        assert "private" not in str(retry.value)


@pytest.mark.parametrize("status", [401, 403])
def test_access_denied_retry_with_new_credentials_keeps_save(status):
    with server() as (client, state, _):
        state["modes"] = [status]
        with pytest.raises(AccessDenied) as failure:
            client.create("k", b"one")
        client.credentials = lambda: ("new-access", "new-secret", "new-token")
        assert isinstance(client.retry(failure.value.save), Written)
        assert state["put_requests"][0] == state["put_requests"][1]
        assert failure.value.save.save_id == state["put_requests"][1][1]
        assert "Credential=new-access/" in state["auth"][-1]["authorization"]


@pytest.mark.parametrize("status", [409, 412])
def test_probe_proven_other_winner_stops_without_fallback(monkeypatch, status):
    with server() as (client, state, _):
        request = client._request
        def replace_during_probe(method, key, body=b"", headers=None, query=None):
            if method == "PUT" and headers and "if-match" in headers:
                state["objects"]["/test/" + key] = (b"other", "changed", "other-save")
                state["modes"] = [status]
            return request(method, key, body, headers, query)
        monkeypatch.setattr(client, "_request", replace_during_probe)
        with pytest.raises(StoreError, match="probe failed"):
            client.probe()
        assert len(state["put_requests"]) == 3
        assert client._quoted is None


CREDENTIAL_CODES = ["ExpiredToken", "TokenRefreshRequired", "InvalidToken", "InvalidAccessKeyId",
                    "SignatureDoesNotMatch", "RequestTimeTooSkewed", "AccessDenied"]


@pytest.mark.parametrize("code", CREDENTIAL_CODES)
@pytest.mark.parametrize("resuming", [False, True])
def test_credential_xml_error_retains_save_and_can_retry(code, resuming):
    with server() as (client, state, _):
        if resuming:
            state["modes"] = ["before"]
            with pytest.raises(Undecided) as first:
                client.create("k", b"one")
            save = first.value.save
        state["modes"] = [(400, ('<Error><Code>' + code + '</Code><Message>private</Message></Error>').encode())]
        with pytest.raises(AccessDenied) as denied:
            client.retry(save) if resuming else client.create("k", b"one")
        assert "private" not in str(denied.value)
        if resuming:
            assert denied.value.save is save
        save = denied.value.save
        client.credentials = lambda: ("new-access", "new-secret", "new-token")
        assert isinstance(client.retry(save), Written)
        assert all(request[1] == save.save_id for request in state["put_requests"])
        assert "Credential=new-access/" in state["auth"][-1]["authorization"]


@pytest.mark.parametrize("body", [b"<Error><Code>UnknownError</Code><Message>private</Message></Error>",
                                  b"<Error><Code>RequestTimeout</Code></Error>", b"private <broken",
                                  b'<?xml version="1.0" encoding="unknown-private-encoding"?><Error/>'])
@pytest.mark.parametrize("resuming", [False, True])
def test_other_4xx_keeps_save_without_guessing(body, resuming):
    with server() as (client, state, _):
        if resuming:
            state["modes"] = ["before"]
            with pytest.raises(Undecided) as first:
                client.create("k", b"one")
            save = first.value.save
        state["modes"] = [(400, body)]
        with pytest.raises(Undecided) as failure:
            client.retry(save) if resuming else client.create("k", b"one")
        assert "private" not in str(failure.value)
        if resuming:
            assert failure.value.save is save
        assert isinstance(client.retry(failure.value.save), Written)
        assert len({request[1] for request in state["put_requests"]}) == 1


@pytest.mark.parametrize("operation", ["get", "list"])
def test_read_expired_token_is_not_missing_or_retried(operation):
    with server() as (client, state, _):
        state["get_modes"] = [(400, b"<Error><Code>ExpiredToken</Code></Error>")]
        with pytest.raises(StoreError):
            getattr(client, operation)("k")
        assert state["get_calls"] == 1


@pytest.mark.parametrize("code,exception", [("ExpiredToken", AccessDenied), ("NoSuchBucket", WriteRefused)])
def test_probe_xml_refusal_preserves_save(code, exception):
    with server() as (client, state, _):
        state["modes"] = [(404 if code == "NoSuchBucket" else 400,
                           ('<Error><Code>' + code + '</Code></Error>').encode())]
        with pytest.raises(exception) as failure:
            client.probe()
        assert failure.value.save.save_id == state["put_requests"][0][1]
        assert client._quoted is None


@pytest.mark.parametrize("status", [204, 307, 400, 404, 408, 429])
def test_an_answer_without_proof_keeps_the_save(status):
    with server() as (client, state, _):
        state["modes"] = [status]
        with pytest.raises(StoreError) as error:
            client.create("k", b"one")
        assert hasattr(error.value, "save")
        assert isinstance(error.value, Undecided)
        assert error.value.status == status


def test_probe_wants_the_save_id_back(monkeypatch):
    with server() as (client, state, _):
        get = client._get
        def without_id(key):
            found = get(key)
            return found and (found[0], None)
        monkeypatch.setattr(client, "_get", without_id)
        with pytest.raises(StoreError, match="probe failed"):
            client.probe()
        assert client._quoted is None


PUT_ANSWERS = [(200, None), (200, "NoEtag"), (204, None), (301, "PermanentRedirect"),
               (307, "TemporaryRedirect"), (400, "ExpiredToken"), (400, "InvalidToken"),
               (400, "TokenRefreshRequired"), (400, "RequestTimeout"), (400, "IncompleteBody"),
               (400, "EntityTooLarge"), (400, "AuthorizationHeaderMalformed"), (400, "KMS.Unknown"),
               (401, None), (403, "AccessDenied"), (403, "InvalidAccessKeyId"),
               (403, "SignatureDoesNotMatch"), (403, "RequestTimeTooSkewed"),
               (404, "NoSuchKey"), (404, "NoSuchBucket"), (405, None), (411, None),
               (408, "RequestTimeout"), (409, "ConditionalRequestConflict"),
               (409, "ConcurrentModification"), (412, "PreconditionFailed"), (429, None),
               (500, None), (501, None), (503, None), (507, None)]


@pytest.mark.parametrize("status,code", PUT_ANSWERS)
@pytest.mark.parametrize("resuming", [False, True])
def test_every_documented_put_answer(status, code, resuming, monkeypatch):
    with server() as (client, state, _):
        first = client.create("k", b"old")
        client._quoted = False
        if resuming:
            state["modes"] = ["before"]
            with pytest.raises(Undecided) as initial:
                client.replace("k", b"new", first.etag)
            save = initial.value.save
        request = client._request
        def reply(method, key, body=b"", headers=None, query=None):
            if method == "PUT":
                xml = ('<Error><Code>' + code + '</Code></Error>').encode() if code else b""
                return status, ({"etag": '"new-etag"'} if status == 200 and code is None else {}), xml
            return request(method, key, body, headers, query)
        monkeypatch.setattr(client, "_request", reply)
        operation = (lambda: client.retry(save)) if resuming else (
            lambda: client.replace("k", b"new", first.etag))
        if status == 200 and code is None:
            assert isinstance(operation(), Written)
            return
        exception = AccessDenied if status in (401, 403) or code in CREDENTIAL_CODES else (
            WriteRefused if not resuming and (status in (405, 411) or code in {
                "PermanentRedirect", "EntityTooLarge", "AuthorizationHeaderMalformed", "NoSuchBucket"})
            else Undecided)
        with pytest.raises(exception) as failure:
            operation()
        assert failure.value.status == status
        assert failure.value.code == (code if status >= 300 else None)
        if resuming:
            assert failure.value.save is save


def test_create_and_replace_need_successful_probe():
    with server() as (client, state, _):
        client._quoted = None
        for operation in (lambda: client.create("k", b"one"), lambda: client.replace("k", b"two", "etag")):
            with pytest.raises(StoreError, match="probe required"):
                operation()
        assert not state["put_requests"]
        client.probe()
        assert isinstance(client.create("k", b"one"), Written)


def test_missing_bucket_is_not_missing_key():
    with server() as (client, state, _):
        state["get_modes"] = [(404, b"<Error><Code>NoSuchBucket</Code></Error>")]
        with pytest.raises(StoreError, match="bucket missing") as failure:
            client.get("k")
        assert (failure.value.status, failure.value.code) == (404, "NoSuchBucket")


@pytest.mark.parametrize("failure_at", ["credentials", "sign", "request", "readback"])
def test_secret_is_not_in_exception_context_chain(failure_at, monkeypatch):
    with server() as (client, state, _):
        def secret(*args, **kwargs):
            raise StoreError("private-secret") if failure_at == "readback" else ValueError("private-secret")
        if failure_at == "credentials":
            client.credentials = secret
        elif failure_at == "sign":
            monkeypatch.setattr("ferry.s3store.sign", secret)
        elif failure_at == "request":
            monkeypatch.setattr("http.client.HTTPConnection.connect", secret)
        else:
            state["modes"] = [408]
            monkeypatch.setattr(client, "_get", secret)
        with pytest.raises(Exception) as failure:
            client.create("k", b"one")
        error = failure.value
        while error:
            assert "private-secret" not in repr(error)
            error = error.__context__


def test_invalid_body_is_not_credentials_unavailable():
    with server() as (client, state, _):
        with pytest.raises(StoreError, match="signing failed"):
            client.create("k", "not bytes")


def test_error_diagnostics_are_bounded_and_safe():
    assert StoreError("safe", 100000, "private\nvalue").status is None
    assert StoreError("safe", 400, "x" * 65).code is None
    assert StoreError("safe", 400, "bad<script>").code is None
    assert StoreError("safe", 400, "KMS.Invalid-Key_1").code == "KMS.Invalid-Key_1"


@pytest.mark.parametrize("status,code", [(204, None), (307, "TemporaryRedirect"),
    (400, "RequestTimeout"), (400, "IncompleteBody"), (404, "NoSuchKey"),
    (408, "RequestTimeout"), (429, None)])
@pytest.mark.parametrize("resuming", [False, True])
def test_uncertain_answer_after_storage_recovers_written(status, code, resuming, monkeypatch):
    with server() as (client, state, _):
        client.probe()
        original = client.create("k", b"old")
        if resuming:
            state["modes"] = ["before"]
            with pytest.raises(Undecided) as first:
                client.replace("k", b"new", original.etag)
            save = first.value.save
        request = client._request
        def store_then_reply(method, key, body=b"", headers=None, query=None):
            answer = request(method, key, body, headers, query)
            if method == "PUT":
                assert answer[0] == 200
                return status, {}, ('<Error><Code>' + code + '</Code></Error>').encode() if code else b""
            return answer
        monkeypatch.setattr(client, "_request", store_then_reply)
        answer = client.retry(save) if resuming else client.replace("k", b"new", original.etag)
        assert isinstance(answer, Written)
        assert client.get("k").body == b"new"
        assert answer.etag == client.get("k").etag


def test_missing_bucket_list_and_exhausted_read_diagnostics():
    with server() as (client, state, _):
        state["get_modes"] = [(404, b"<Error><Code>NoSuchBucket</Code></Error>")]
        with pytest.raises(StoreError, match="bucket missing") as missing:
            client.list("k")
        assert (missing.value.status, missing.value.code) == (404, "NoSuchBucket")
        state["get_modes"] = [(503, b"<Error><Code>SlowDown</Code></Error>")] * 3
        with pytest.raises(StoreError, match="read retries exhausted") as unavailable:
            client.get("k")
        assert (unavailable.value.status, unavailable.value.code) == (503, "SlowDown")


def test_successful_xml_object_is_not_an_error():
    with server() as (client, state, _):
        body = b"<document><Code>NoSuchBucket</Code></document>"
        assert isinstance(client.create("k", body), Written)
        assert client.get("k").body == body


def test_probe_normalizes_bare_response_etags(monkeypatch):
    with server() as (client, state, _):
        state["quoted"] = True
        request = client._request
        def bare_etag(*args, **kwargs):
            status, headers, body = request(*args, **kwargs)
            return status, {k: v.strip('"') if k.lower() == "etag" else v for k, v in headers.items()}, body
        monkeypatch.setattr(client, "_request", bare_etag)
        client.probe()
        assert client._quoted is True


def test_versions_exact_key_oldest_and_delete_marker(monkeypatch):
    client = S3Store("http://example.com", "bucket", lambda: ("a", "b", None))
    calls = []

    def read(key, query=None):
        calls.append((key, query))
        if key:
            version = query["versionId"]
            return 200, {"ETag": version, "x-amz-meta-ferry-save-id": "save-" + version}, version.encode()
        if "key-marker" not in query:
            return 200, {}, b'''<ListVersionsResult><IsTruncated>true</IsTruncated>
                <Version><Key>runs/a-extra</Key><VersionId>skip</VersionId></Version>
                <DeleteMarker><Key>runs/a</Key><VersionId>delete</VersionId></DeleteMarker>
                <Version><Key>runs/a</Key><VersionId>new</VersionId></Version>
                <NextKeyMarker>runs/a</NextKeyMarker><NextVersionIdMarker>new</NextVersionIdMarker>
                </ListVersionsResult>'''
        return 200, {}, b'''<ListVersionsResult><IsTruncated>false</IsTruncated>
            <Version><Key>runs/a</Key><VersionId>old</VersionId></Version></ListVersionsResult>'''

    monkeypatch.setattr(client, "_read", read)
    versions = client.versions("runs/a")
    assert [version.version_id for version in versions] == ["old", "new", "delete"]
    assert versions[0].body == b"old"
    assert versions[0].save_id == "save-old"
    assert versions[-1].delete_marker
    assert all(query.get("versionId") != "skip" for _, query in calls)
    assert calls[-2][1]["version-id-marker"] == "new"
    assert "old" not in repr(versions[0])


@pytest.mark.parametrize("status,body,expected", [
    (404, b"", "unknown"),
    (404, b"<Error><Code>ObjectLockConfigurationNotFoundError</Code></Error>", "none"),
    (404, b"<Error><Code>NoSuchBucket</Code></Error>", "unknown"),
    (200, b'<?xml version="1.0" encoding="private-encoding"?><ObjectLockConfiguration/>', "unknown"),
    (403, b"private error", "unknown"),
    (200, b"bad XML", "unknown"),
    (200, b"<ObjectLockConfiguration><ObjectLockEnabled>Enabled</ObjectLockEnabled></ObjectLockConfiguration>", "unlocked-retention"),
    (200, b"<ObjectLockConfiguration><ObjectLockEnabled>Enabled</ObjectLockEnabled><Rule><DefaultRetention><Mode>COMPLIANCE</Mode><Days>1</Days></DefaultRetention></Rule></ObjectLockConfiguration>", "retained"),
    (200, b"<ObjectLockConfiguration><ObjectLockEnabled>Enabled</ObjectLockEnabled><Rule><DefaultRetention><Mode>GOVERNANCE</Mode><Years>2</Years></DefaultRetention></Rule></ObjectLockConfiguration>", "retained"),
    (200, b"<ObjectLockConfiguration><ObjectLockEnabled>Enabled</ObjectLockEnabled><Rule><DefaultRetention><Mode>COMPLIANCE</Mode><Days>no</Days></DefaultRetention></Rule></ObjectLockConfiguration>", "unknown"),
])
def test_object_lock_classification(monkeypatch, status, body, expected):
    client = S3Store("http://example.com", "bucket", lambda: ("a", "b", None))
    monkeypatch.setattr(client, "_read", lambda *args, **kwargs: (status, {}, body))
    assert client.object_lock() == expected


def test_versions_encoding_is_sanitized(monkeypatch):
    client = S3Store("http://example.com", "bucket", lambda: ("a", "b", None))
    monkeypatch.setattr(client, "_read", lambda *args, **kwargs: (
        200, {}, b'<?xml version="1.0" encoding="private-encoding"?><ListVersionsResult/>'))
    with pytest.raises(StoreError) as error:
        client.versions("run")
    assert "private" not in str(error.value)


@pytest.mark.parametrize("fault", [None, "before", "after"])
def test_add_needs_no_probe_and_retains_conditional_save(fault):
    with server() as (client, state, _):
        client._quoted = None
        if fault:
            state["modes"] = [fault]
        if fault == "before":
            with pytest.raises(Undecided) as error:
                client.add("runs/a", b"original")
            saved = error.value.save
            assert isinstance(client.retry(saved), Written)
            assert state["put_requests"][0] == state["put_requests"][1]
        else:
            assert isinstance(client.add("runs/a", b"original"), Written)
        assert client._quoted is None
        assert state["put_requests"][0][2:] == (None, "*")
        assert client.add("runs/a", b"other") == LOST
        assert client.get("runs/a").body == b"original"


def test_add_warns_caller_about_versioned_condition():
    with server() as (client, state, _):
        client._quoted = None
        state["ignore_create"] = True  # Ceph with versions accepts both PUTs.
        assert isinstance(client.add("runs/a", b"original"), Written)
        assert isinstance(client.add("runs/a", b"shadow"), Written)
        assert "oldest version" in client.add.__doc__
