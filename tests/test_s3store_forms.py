"""Runtime etag form changes must prove conditions before retrying real saves."""
import pytest

from ferry.s3store import S3Store, StoreError, Undecided, Written
from s3_form_backend import FormS3
from test_s3state import Clock, S3State, database


def prepared():
    store = FormS3()
    store.probe()
    first = store.create("state", b"one")
    store.requests.clear()
    return store, first


def real_puts(store):
    return [request for request in store.requests if request[0:2] == ("PUT", "state")]


@pytest.mark.parametrize("status", [409, 412])
def test_form_changes_back_and_forth_preserve_save_identity(status):
    store, first = prepared()
    store.reject_status = status
    for quoted, body in [(True, b"two"), (False, b"three"), (True, b"four")]:
        store.requests.clear()
        store.form = quoted
        result = store.replace("state", body, first.etag)
        assert isinstance(result, Written)
        requests = real_puts(store)
        assert len(requests) == 2
        assert requests[0][3]["x-amz-meta-ferry-save-id"] == requests[1][3]["x-amz-meta-ferry-save-id"]
        assert requests[0][3]["if-match"].strip('"') == requests[1][3]["if-match"].strip('"')
        assert requests[1][3]["if-match"].startswith('"') == quoted
        assert store._quoted == quoted
        assert store.get("state").body == body
        first = result


def test_ignored_alternate_form_never_reaches_real_save():
    store, first = prepared()
    store.form_rules = {False: "reject", True: "ignore"}
    with pytest.raises(Undecided) as failure:
        store.replace("state", b"two", first.etag)
    assert failure.value._rejected_match
    assert failure.value.save.condition == ("if-match", first.etag.strip('"'))
    assert len(real_puts(store)) == 1
    assert store.get("state").body == b"one"
    assert store._quoted is False


def test_proof_requires_metadata_roundtrip():
    store, first = prepared()
    store.form = True
    store.hide_probe_metadata = True
    with pytest.raises(Undecided):
        store.replace("state", b"two", first.etag)
    assert len(real_puts(store)) == 1
    assert store.get("state").body == b"one"


def test_switch_is_bounded_when_real_gateway_changes_again(monkeypatch):
    store, first = prepared()
    request = store._request
    def change_on_real_send(method, key, body=b"", headers=None, query=None):
        if method == "PUT" and key == "state":
            store.form = not headers["if-match"].startswith('"')
        return request(method, key, body, headers, query)
    monkeypatch.setattr(store, "_request", change_on_real_send)
    with pytest.raises(Undecided) as failure:
        store.replace("state", b"two", first.etag)
    assert len(real_puts(store)) == 2
    assert len({item[3]["x-amz-meta-ferry-save-id"] for item in real_puts(store)}) == 1
    assert failure.value.save.condition == ("if-match", first.etag.strip('"'))
    assert store.get("state").body == b"one"


def test_two_gateways_change_form_every_second_answer():
    store, first = prepared()
    store.gateway_cycle = [False, True]
    for index in range(20):
        store.requests.clear()
        body = str(index).encode()
        try:
            first = store.replace("state", body, first.etag)
        except Undecided as error:
            assert error.save.body == body
        assert len(real_puts(store)) <= 2
        assert all(item[3].get("if-match") for item in real_puts(store))


@pytest.mark.parametrize("operation", ["save", "renew"])
def test_apply_stays_closed_through_alternate_proof(monkeypatch, operation):
    store, clock, db = FormS3(), Clock(), database()
    state = S3State(store, clock=clock)
    state.initialize(db)
    assert state.acquire(db)
    previous = state.save(db)
    store.form = not store._quoted
    request = store._request
    observed = []
    def check_gate(method, key, body=b"", headers=None, query=None):
        if key.startswith(".ferry-probe/"):
            observed.append(state.may_start_apply(previous))
        return request(method, key, body, headers, query)
    monkeypatch.setattr(store, "_request", check_gate)
    if operation == "save":
        current = state.save(db)
    else:
        state.renew()
        current = previous
    assert observed and not any(observed)
    assert state.may_start_apply(current)


def test_probe_does_not_publish_an_unproven_form(monkeypatch):
    store = FormS3()
    request = store._request
    checks = []
    def check_gate(method, key, body=b"", headers=None, query=None):
        if method == "PUT" and headers and "if-match" in headers:
            checks.append(store._quoted)
        return request(method, key, body, headers, query)
    monkeypatch.setattr(store, "_request", check_gate)
    store.probe()
    assert checks and all(value is None for value in checks)


def test_both_forms_to_quoted_only_needs_no_switch():
    store = FormS3()
    store.form_rules = {False: "check", True: "check"}
    store.probe()
    assert store._quoted is True
    first = store.create("state", b"one")
    store.requests.clear()
    store.form_rules = {False: "reject", True: "check"}
    assert isinstance(store.replace("state", b"two", first.etag), Written)
    assert len(real_puts(store)) == 1
    assert not any(item[1].startswith(".ferry-probe/") for item in store.requests)



def test_modern_versioned_state_works_without_versioning_error():
    store, clock, db = FormS3(), Clock(), database()
    store.modern_versions = True
    store.form_rules = {False: "check", True: "check"}
    state = S3State(store, clock=clock)
    state.initialize(db)
    assert state.acquire(db)
    store.versioned = True
    state.renew()
    receipt = state.save(db)
    assert state.may_start_apply(receipt)
    # A new store's startup proof also succeeds with versions already enabled.
    store.probe()
    assert store._quoted is True
