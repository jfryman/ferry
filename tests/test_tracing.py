"""OpenTelemetry traces (#134): the span tree of a job, nothing secret on it, and no-op when off."""

import json
import os
import shutil
import textwrap

import pytest
from fakes import ev_stats, stats
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from test_service import World, sign

from ferry import tracing
from ferry.credentials import OpenBao, OpenBaoSettings, job_credentials
from ferry.executor import ExecutorRunner
from ferry.runner import AnsibleRunner, RunRequest

T0 = 1_765_000_000.0  # the fake run's clock, epoch seconds


def timed_run():
    """A plan run as ferry_events writes it, with play/task starts and times."""
    lines = [
        {"type": "play", "play": "ntp", "t": T0},
        {"type": "task", "play": "ntp", "task": "Install chrony", "action": "ansible.builtin.package",
         "role": "chrony", "handler": False, "t": T0 + 0.1},
        {"type": "result", "play": "ntp", "host": "ntp-1", "task": "Install chrony", "status": "ok",
         "changed": False, "diff": [], "msg": None, "no_log": False, "action": "x", "role": "chrony", "t": T0 + 1.0},
        {"type": "task", "play": "ntp", "task": "Write chrony.conf", "action": "ansible.builtin.template",
         "role": "chrony", "handler": False, "t": T0 + 1.1},
        {"type": "result", "play": "ntp", "host": "ntp-1", "task": "Write chrony.conf", "status": "changed",
         "changed": True, "diff": [{"before": "a\n", "after": "b\n"}], "msg": "SHOULD-NOT-BE-TRACED",
         "no_log": False, "action": "x", "role": "chrony", "t": T0 + 2.0},
    ]
    return ([json.dumps(e) for e in lines] + [ev_stats(**{"ntp-1": stats(ok=1, changed=1)})], 0)


@pytest.fixture
def spans():
    exporter = InMemorySpanExporter()
    assert tracing.setup(exporter=exporter)
    yield exporter
    tracing.shutdown()


@pytest.fixture
def world(repo, tmp_path):
    return World(repo, tmp_path / "world", runs=(timed_run(),))


def by_name(finished):
    out = {}
    for s in finished:
        out.setdefault(s.name, []).append(s)
    return out


def children(finished, parent):
    return [s for s in finished if s.parent is not None and s.parent.span_id == parent.context.span_id]


def deliver(world, event, payload):
    """Through receive(), the HTTP entry point, so the intake is timed."""
    body = json.dumps(payload).encode()
    return world.svc.receive({"X-GitHub-Event": event, "X-GitHub-Delivery": "d-1",
                              "X-Hub-Signature-256": sign(body)}, body)


def test_a_plan_is_one_trace_job_phases_run_play_task(world, spans):
    status, _ = deliver(world, "pull_request", world.pr_event())
    assert status == 202
    [plan] = world.drain()
    assert plan["ok"], plan
    finished = spans.get_finished_spans()
    named = by_name(finished)

    [job] = named["ferry.job"]
    assert job.parent is None
    assert {s.context.trace_id for s in finished} == {job.context.trace_id}  # one trace
    a = job.attributes
    assert (a["ferry.action"], a["ferry.change"], a["ferry.sha"], a["ferry.repo"], a["ferry.result"]) == (
        "plan", 1, world.sha, "acme/ansible", "ok")

    phases = {s.name for s in children(finished, job)}
    assert {"ferry.intake", "ferry.queue_wait", "ferry.checkout", "ferry.scope", "ferry.lock",
            "ansible.run", "ferry.comment"} <= phases
    intake, = named["ferry.intake"]
    wait, = named["ferry.queue_wait"]
    assert job.start_time == intake.start_time <= intake.end_time <= wait.start_time <= wait.end_time
    assert {s.attributes["ferry.checkout.ref"] for s in named["ferry.checkout"]} == {"default_branch", "change"}

    [run] = named["ansible.run"]
    assert run.attributes["ansible.check"] is True and run.attributes["ansible.host_count"] == 1
    [play] = children(finished, run)
    assert play.name == "ansible.play ntp" and play.attributes["ansible.play.host_count"] == 1
    assert play.attributes["ansible.play.changed_count"] == 1
    tasks = sorted(children(finished, play), key=lambda s: s.start_time)
    assert [t.name for t in tasks] == ["ansible.task Install chrony", "ansible.task Write chrony.conf"]
    assert tasks[1].attributes["ansible.task.changed_count"] == 1
    assert tasks[1].attributes["ansible.task.action"] == "ansible.builtin.template"
    assert tasks[0].start_time == int((T0 + 0.1) * 1e9) and tasks[1].end_time >= tasks[1].start_time
    # Results never reach a span: no msg, no diff.
    assert "SHOULD-NOT-BE-TRACED" not in json.dumps([dict(s.attributes) for s in finished])

    # The trace is findable from the PR, from /jobs, and Ansible got the context.
    tid = f"{job.context.trace_id:032x}"
    assert f"trace `{tid}`" in world.comments[-1]["body"]
    [row] = world.svc.state.jobs()
    assert row["trace_id"] == tid
    tp = world.runner.requests[-1].extra_env["TRACEPARENT"]
    assert tp.startswith(f"00-{tid}-") and tp.split("-")[2] == f"{run.context.span_id:016x}"


def test_no_exporter_no_spans_no_trace_anywhere(world):
    assert not tracing.enabled()
    deliver(world, "pull_request", world.pr_event())
    [plan] = world.drain()
    assert plan["ok"], plan
    assert "trace `" not in world.comments[-1]["body"]
    assert world.svc.state.jobs()[0]["trace_id"] is None
    assert "TRACEPARENT" not in world.runner.requests[-1].extra_env
    with tracing.span("x") as s:
        s.set_attribute("a", 1)
        s.error("nope")
    assert tracing.trace_id() is None and tracing.traceparent() is None


def test_off_unless_an_endpoint_is_configured():
    assert not tracing.configured({})
    assert not tracing.setup(env={})
    assert tracing.configured({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"})
    assert tracing.configured({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://collector:4318/v1/traces"})
    assert not tracing.configured({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_SDK_DISABLED": "true"})
    assert not tracing.configured({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_TRACES_EXPORTER": "none"})


def test_setup_from_env_uses_otlp_and_the_service_name():
    env = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9", "OTEL_SERVICE_NAME": "ferry-test"}
    try:
        assert tracing.setup(env=env)
        assert tracing._provider.resource.attributes["service.name"] == "ferry-test"
        assert tracing._provider.resource.attributes["service.version"]
    finally:
        tracing.shutdown()  # no spans were made: nothing is sent


class FakeBao:
    def __call__(self, method, url, headers, body):
        path = url.split("/v1/", 1)[1]
        if path == "auth/jwt-nomad/login":
            return 200, b'{"auth": {"client_token": "s.SECRET-TOKEN"}}'
        if path == "ssh-client-signer/sign/ferry":
            return 200, b'{"data": {"signed_key": "ssh-ed25519-cert-v01@openssh.com AAAASECRETCERT"}}'
        if path == "infra/data/ansible/vault-password":
            return 200, b'{"data": {"data": {"password": "canary"}}}'
        if path == "auth/token/revoke-self":
            return 204, b""
        return 404, b'{"errors": []}'


def test_credentials_spans_carry_only_role_mount_and_ttl(tmp_path, spans):
    jwt = tmp_path / "nomad.jwt"
    jwt.write_text("workload.jwt.SECRET\n")
    settings = OpenBaoSettings(addr="https://bao:8200", jwt_file=str(jwt), ca_cert="/ca.pem", ssh_ttl="20m",
                               vault_password_path="infra/data/ansible/vault-password")
    with tracing.span("ferry.job"):
        with job_credentials(OpenBao(settings, FakeBao()), ssh_user="root") as env:
            key_file = env["ANSIBLE_PRIVATE_KEY_FILE"]
    named = by_name(spans.get_finished_spans())
    [creds] = named["ferry.credentials"]
    assert {s.name for s in children(spans.get_finished_spans(), creds)} == {
        "ferry.credentials.openbao_login", "ferry.credentials.ssh_sign", "ferry.credentials.vault_file"}
    allowed = {"ferry.openbao.auth_role", "ferry.openbao.auth_mount", "ferry.ssh.role", "ferry.ssh.mount",
               "ferry.ssh.ttl", "ferry.playbook_lookups"}
    for name in ("ferry.credentials", "ferry.credentials.openbao_login", "ferry.credentials.ssh_sign",
                 "ferry.credentials.vault_file"):
        [s] = named[name]
        assert set(s.attributes) <= allowed, (name, dict(s.attributes))
    assert creds.attributes["ferry.ssh.ttl"] == "20m" and creds.attributes["ferry.ssh.role"] == "ferry"
    dump = json.dumps([dict(s.attributes) for s in spans.get_finished_spans()])
    for secret in ("SECRET", "canary", "AAAA", key_file, "infra/data"):
        assert secret not in dump


def test_secret_shaped_attribute_names_are_dropped(spans):
    with tracing.span("x", {"vault_token": "a", "ssh_private_key": "b", "db.password": "c", "jwt": "d",
                            "client_secret": "e", "ferry.ssh.ttl": "20m"}) as s:
        s.set_attribute("OPENBAO_TOKEN", "f")
        s.set_attributes({"ansible_become_password": "g", "ferry.ok": True})
    [x] = spans.get_finished_spans()
    assert dict(x.attributes) == {"ferry.ssh.ttl": "20m", "ferry.ok": True}


def test_exceptions_record_their_type_only(spans):
    with pytest.raises(RuntimeError):
        with tracing.span("x"):
            raise RuntimeError("host db-1.internal said password=hunter2")
    [x] = spans.get_finished_spans()
    assert x.status.description == "RuntimeError" and not x.events
    assert "hunter2" not in json.dumps(dict(x.attributes))


def test_executor_request_carries_the_trace_context(tmp_path):
    runner = ExecutorRunner(str(tmp_path / "sock"), tmp_path, "BUSY")
    tp = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    msg = runner.request(RunRequest("site.yml", "inv.yml", extra_env={"TRACEPARENT": tp}))
    assert msg["env"]["TRACEPARENT"] == tp


def test_footer_takes_only_a_hex_trace_id():
    from ferry.render import _trace_line
    assert _trace_line("0123456789abcdef0123456789abcdef").strip() == "<sub>trace `0123456789abcdef0123456789abcdef`</sub>"
    assert _trace_line(None) == "" and _trace_line("`) [x](http://evil)") == ""


@pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible-playbook not installed")
def test_real_ansible_run_gives_play_and_task_spans(tmp_path, spans):
    (tmp_path / "inv.yml").write_text("all: {hosts: {a: {ansible_connection: local, ansible_python_interpreter: "
                                      "auto_silent}, b: {ansible_connection: local, ansible_python_interpreter: auto_silent}}}\n")
    (tmp_path / "pb.yml").write_text(textwrap.dedent(f"""
        - name: first play
          hosts: all
          gather_facts: false
          tasks:
            - name: Write a file
              ansible.builtin.copy: {{content: "TOPSECRET-ARG\\n", dest: "{tmp_path}/x-{{{{ inventory_hostname }}}}.txt"}}
              notify: bounce
            - name: Skip me
              ansible.builtin.debug: {{msg: hi}}
              when: false
          handlers:
            - name: bounce
              ansible.builtin.debug: {{msg: bounced}}
        - name: second play
          hosts: a
          gather_facts: false
          tasks:
            - name: Fail softly
              ansible.builtin.fail: {{msg: nope}}
              ignore_errors: true
    """))
    with tracing.span("ferry.job"):
        res = tracing.run(AnsibleRunner(tmp_path, "BUSY"), RunRequest("pb.yml", "inv.yml", None, check=False))
    assert res.rc == 0, res.log_tail
    finished = spans.get_finished_spans()
    [run] = by_name(finished)["ansible.run"]
    under_run = children(finished, run)
    # Parsing the events file happens inside the runner, so under ansible.run, after the plays.
    assert "ferry.results.parse" in {s.name for s in under_run}
    plays = sorted((s for s in under_run if s.name.startswith("ansible.play")), key=lambda s: s.start_time)
    assert [p.name for p in plays] == ["ansible.play first play", "ansible.play second play"]
    first = next(p for p in plays if p.name == "ansible.play first play")
    second = next(p for p in plays if p.name == "ansible.play second play")
    tasks = {t.name: t for t in children(finished, first)}
    assert set(tasks) == {"ansible.task Write a file", "ansible.task Skip me", "ansible.task bounce"}
    assert tasks["ansible.task Write a file"].attributes["ansible.task.changed_count"] == 2
    assert tasks["ansible.task Write a file"].attributes["ansible.task.host_count"] == 2
    assert tasks["ansible.task Skip me"].attributes["ansible.task.skipped_count"] == 2
    assert tasks["ansible.task bounce"].attributes["ansible.task.handler"] is True
    assert first.attributes["ansible.play.host_count"] == 2 and first.end_time <= second.start_time
    [soft] = children(finished, second)
    assert soft.attributes["ansible.task.ignored_count"] == 1 and soft.attributes["ansible.task.failed_count"] == 0
    dump = json.dumps([dict(s.attributes) for s in finished]) + json.dumps(res.timeline)
    assert "TOPSECRET" not in dump
    assert os.path.exists(tmp_path / "x-a.txt")


def test_a_no_host_plan_has_the_trace_footer_too(repo, spans):
    from fakes import FakeRunner, FakeVCS
    from ferry import config
    from ferry.engine import Engine
    from ferry.locks import MemoryLocks
    cfg = config.load(repo / "ferry.yaml")
    vcs = FakeVCS()
    vcs.add_cr(1, "c" * 40, files=["README.md"])
    with tracing.span("ferry.job") as job:
        out = Engine(cfg, repo, FakeRunner(), vcs, MemoryLocks()).plan(1, "c" * 40, "pip")
        tid = tracing.trace_id()
    assert out.ok and "Nothing to plan" in vcs.notes[1][-1].body
    assert f"trace `{tid}`" in vcs.notes[1][-1].body


def test_ack_lookup_reach_and_collections_have_spans(world, spans, tmp_path, monkeypatch):
    deliver(world, "pull_request", world.pr_event())
    world.drain()
    named = by_name(spans.get_finished_spans())
    [job] = named["ferry.job"]
    assert {"ferry.change_lookup", "ferry.changed_files", "ferry.reach"} <= {
        s.name for s in children(spans.get_finished_spans(), job)}
    # Collections: only when the checkout has a requirements.yml.
    (tmp_path / "requirements.yml").write_text("collections: []\n")
    monkeypatch.setattr(world.svc.workspace, "collections", lambda checkout, **kw: {})
    spans.clear()
    with tracing.span("ferry.job"):
        world.svc._collections(tmp_path)
    assert [s.attributes["ferry.collections.where"] for s in by_name(spans.get_finished_spans())["ferry.collections"]] == ["local"]
