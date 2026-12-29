"""A changed task without a diff: the report says what the task was asked to do.

Arguments are chosen in the callback, so whatever isn't on its list must be missing from the events file itself."""
import json
import shutil
import textwrap
from types import SimpleNamespace

import pytest

from ferry import report
from ferry.audit import _sanitized_event, task_results
from ferry.galaxy import _reason
from ferry.results import parse_events
from ferry.runner import AnsibleRunner, RunRequest
from ferry.sanitize import Redactor

RED = Redactor()
needs_ansible = pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible-playbook not installed")
SECRETS = ("hunter2", "s3cret", "t0ken", "sig=", "us3r", "p4ss", "hidden-item", "abc123")


@pytest.fixture(scope="module")
def whole_run(tmp_path_factory):
    """A real run in check mode against this machine: (its result, the events the callback wrote)."""
    root = tmp_path_factory.mktemp("asked")
    (root / "inv.yml").write_text(
        "all: {hosts: {testhost: {ansible_connection: local, ansible_python_interpreter: auto_silent}}}\n")
    (root / "library").mkdir()
    # Stand-ins that answer like the real modules, so that the run needs no root, no network and no systemd.
    fake = textwrap.dedent('''
        from ansible.module_utils.basic import AnsibleModule
        m = AnsibleModule(argument_spec=dict(%s), supports_check_mode=True)
        m.exit_json(changed=True, msg="%s")
    ''')
    specs = {
        "get_url": ("url=dict(), dest=dict(), url_password=dict(no_log=True), headers=dict(type='dict')", "OK (3817 bytes)"),
        "mount": ("src=dict(), path=dict(aliases=['name']), fstype=dict(), state=dict(), opts=dict()", ""),
        "systemd_service": ("name=dict(), state=dict(), enabled=dict(type='bool'), daemon_reload=dict(type='bool', default=False)", ""),
        "apt_repository": ("repo=dict(), state=dict()", ""),
        "unknown_thing": ("name=dict(), key=dict()", "done"),
    }
    for name, (spec, msg) in specs.items():
        (root / "library" / f"{name}.py").write_text("#!/usr/bin/python\n" + fake % (spec, msg))
    (root / "pb.yml").write_text(textwrap.dedent('''
        - hosts: all
          gather_facts: false
          tasks:
            - name: Download
              get_url: {url: "https://us3r:p4ss@example.com/a.asc?sig=abc123#x", dest: /tmp/a.asc, url_password: hunter2, headers: {X-Token: t0ken}}
            - name: Command
              ansible.builtin.command: {cmd: "/usr/bin/gpg --passphrase s3cret -o /tmp/y /tmp/x", creates: /nope}
            - name: Shell with an assignment
              ansible.builtin.shell: {cmd: "TOKEN=t0ken true", creates: /nope}
            - name: Mount
              mount: {src: //us3r:p4ss@nas/share, path: /mnt/x, fstype: cifs, state: mounted, opts: "password=hunter2"}
            - name: Repository
              apt_repository: {repo: "deb [signed-by=/k.gpg] https://us3r:p4ss@apt.example.com stable main", state: present}
            - name: Restart
              systemd_service: {name: "{{ item }}", state: restarted}
              loop: [a.service, b.service]
            - name: Stop
              systemd_service: {name: c.service, enabled: false}
            - name: Secret download
              get_url: {url: https://example.com/hidden-item, dest: /tmp/s}
              no_log: true
            - name: Unknown module
              unknown_thing: {name: x, key: hunter2}
    '''))
    lines = []
    runner = AnsibleRunner(root, "BUSY")
    runner.on_event = lines.append
    return runner.run(RunRequest("pb.yml", "inv.yml", None, check=True, diff=True)), lines


@pytest.fixture(scope="module")
def ran(whole_run):
    return whole_run[0]


@pytest.fixture(scope="module")
def ran_events(whole_run):
    return "\n".join(json.dumps(ev) for ev in whole_run[1])


@needs_ansible
def test_what_the_callback_writes(ran):
    asked = {c.task: c.asked for c in ran.changes}
    assert asked == {
        "Download": ["get_url url=https://example.com/a.asc dest=/tmp/a.asc"],
        "Command": ["command /usr/bin/gpg (arguments not shown)"],
        "Shell with an assignment": ["shell (arguments not shown)"],
        "Mount": ["mount src=//nas/share path=/mnt/x fstype=cifs state=mounted"],
        "Repository": ["apt_repository repo=deb [signed-by=/k.gpg] https://apt.example.com stable main state=present"],
        "Restart": ["systemd_service name=a.service state=restarted", "systemd_service name=b.service state=restarted"],
        "Stop": ["systemd_service name=c.service enabled=false"],
        "Secret download": [],
        "Unknown module": [],
    }


@needs_ansible
def test_no_argument_outside_the_list_gets_out(ran):
    everything = json.dumps([c.__dict__ for c in ran.changes])
    rep = report.build(ran, None, [], RED)
    everything += report.full(rep, "t", RED, None) + report.comment(rep, "h", "", 20000, RED, "")
    assert not [s for s in SECRETS if s in everything]


@needs_ansible
def test_the_reader_sees_what_would_happen(ran):
    body = report.comment(report.build(ran, None, [], RED), "h", "", 20000, RED, "")
    assert "_changed; no diff from this module_\n\n- " in body
    assert "example.com/a.asc" in body
    assert "name=b.service state=restarted" in body
    secret = body[body.index("Secret download"):]
    assert "no_log task: changed, details hidden." in secret[:300]
    # A module's own message can hold anything: it stays on the audit page.
    assert "3817 bytes" not in body and "done" not in body


@pytest.mark.parametrize("action", ["uri", "ansible.builtin.uri"])
@pytest.mark.parametrize("url, shown", [
    ("https://hooks.example.com:8443/services/T0PATH/abc?x=1", "https://hooks.example.com:8443/..."),
    ("https://me:pw@api.example.com/botT0PATH/send", "https://api.example.com/..."),
    ("https://example.com", "https://example.com/..."),
    ("{{ T0PATH }}", None)])
def test_a_called_url_shows_its_host_only(action, url, shown):
    """Webhook and bot addresses carry the secret in the path. (Ansible skips uri in check mode: applies only.)"""
    pytest.importorskip("ansible")
    from ferry.ansible.callback_plugins.ferry_events import _asked
    line, = _asked(SimpleNamespace(action=action), {"changed": True, "invocation": {"module_args": {"url": url, "method": "POST"}}})
    assert line == "uri method=POST" + (f" url={shown}" if shown else "")


@pytest.mark.parametrize("args, line", [
    ({"repo": "S3CR@example.com:repo.git"}, "git repo=example.com:repo.git"),
    ({"repo": "https://u:S3CR@example.com/r.git#S3CR"}, "git repo=https://example.com/r.git"),
    ({"repo": "//u:S3CR@[::1]/x?q=S3CR"}, "git repo=//[::1]/x"),
    ({"repo": "https://u:S3/CR@example.com/r.git"}, None),  # where the user part ends isn't clear: nothing
    ({"repo": "https://u:S3?CR@example.com/r.git"}, None),
    ({"repo": "https://a.com/x https://u:S3CR@b.com/y"}, "git repo=https://a.com/x https://b.com/y"),
    ({"repo": "VALUE_SPECIFIED_IN_NO_LOG_PARAMETER"}, None)])
def test_addresses(args, line):
    pytest.importorskip("ansible")
    from ferry.ansible.callback_plugins.ferry_events import _asked
    assert _asked(SimpleNamespace(action="git"), {"changed": True, "invocation": {"module_args": args}}) == ([line] if line else [])


@pytest.mark.parametrize("args, program", [
    ({"argv": ["/usr/bin/gpg", "--passphrase", "S3CR"]}, "/usr/bin/gpg"), ({"cmd": "systemctl reload x"}, "systemctl"),
    ({"_raw_params": "S3CR=1 run"}, ""), ({"argv": ["/tmp/S3CR"]}, ""), ({"cmd": "/opt/tool/S3CR/run"}, ""),
    ({"cmd": "'unbalanced"}, ""), ({"argv": []}, ""), ({}, "")])
def test_programs(args, program):
    pytest.importorskip("ansible")
    from ferry.ansible.callback_plugins.ferry_events import _asked
    line, = _asked(SimpleNamespace(action="command"), {"changed": True, "invocation": {"module_args": args}})
    assert line == " ".join(w for w in ("command", program, "(arguments not shown)") if w)


@pytest.mark.parametrize("module, args, line", [
    ("systemd", {"name": "agent@web.service", "state": "restarted"}, "systemd name=agent@web.service state=restarted"),
    ("apt", {"package": ["curl", "https://u:S3CR@e.com/a.deb?k=S3CR"], "state": "present"}, "apt name=curl,https://e.com/a.deb state=present"),
    ("pip", {"name": ["git+https://S3CR@e.com/x@v1"], "state": "present"}, "pip state=present")])
def test_names_can_be_addresses(module, args, line):
    pytest.importorskip("ansible")
    from ferry.ansible.callback_plugins.ferry_events import _asked
    assert _asked(SimpleNamespace(action=module), {"changed": True, "invocation": {"module_args": args}}) == [line]


def event(host, task="Get it", **more):
    return json.dumps({"type": "result", "play": "p", "host": host, "task": task, "action": "get_url", "role": None,
                       "status": "changed", "changed": True, "no_log": False, "diff": [], "msg": None, **more})


def built(*lines):
    run = parse_events(list(lines), "BUSY")
    return run, report.build(run, None, [], RED)


def test_ten_messages_stay_one_change():
    _, rep = built(*(event(f"web{i:02}", msg=f"OK ({3800 + i} bytes)", asked=["get_url url=https://e.com/x dest=/x"])
                     for i in range(10)))
    assert len(rep.changes) == 1 and len(rep.changes[0].variants) == 1
    assert rep.changes[0].variants[0].more == "- `get_url url=https://e.com/x dest=/x`"


def test_targets_still_tell_hosts_apart():
    """What a task was asked to do is an addition: hosts are grouped as they were without it."""
    def fingerprints(**more):
        _, rep = built(*(event(h, target=t, **({k: [f"get_url dest={t}"] for k in more})) for h, t in
                         (("web01", "/a"), ("web02", "/a"), ("web03", "/b"))))
        return [(v.fp, v.hosts) for v in rep.changes[0].variants]
    assert fingerprints(asked=1) == fingerprints() and len(fingerprints()) == 2


def test_failures_keep_their_place_in_a_short_comment():
    failure = "FAILURE_DETAIL_" + "x" * 286
    lines = [event("web01", "Broken", status="failed", changed=False, msg=failure)]
    for budget in range(1200, 6000, 100):
        def comment(*more):
            _, rep = built(*lines, *(event("web01", f"Restart {i}", action="service", **dict(more)) for i in range(8)))
            return report.comment(rep, "h", "", budget, RED, "")
        plain, asked = comment(), comment(("asked", ["service name=x state=restarted"]))
        assert (failure in asked) == (failure in plain), budget
        assert len(asked) <= max(budget, len(plain)), budget


def test_what_was_asked_can_differ_by_host():
    _, rep = built(event("web01", asked=["get_url dest=/a"]), event("web02", asked=["get_url dest=/a"]), event("web03", asked=["get_url dest=/b"]))
    variant, = rep.changes[0].variants
    assert "dest=/a" in variant.more and "dest=/b" not in variant.more and "differs by host" in variant.more


def test_host_names_alone_are_no_difference():
    _, rep = built(*(event(h, asked=[f"get_url dest=/etc/{h}.pem"]) for h in ("web01", "web02")))
    variant, = rep.changes[0].variants
    assert "differs by host" not in variant.more


def test_a_diff_is_shown_alone():
    _, rep = built(event("web01", diff=[{"before": "a\n", "after": "b\n"}], msg="fine", asked=["get_url dest=/a"]))
    variant, = rep.changes[0].variants
    assert variant.text and not variant.more


def test_a_sensitive_path_keeps_its_message_to_itself():
    red = Redactor(sensitive_paths=["/etc/keys/*"])
    run = parse_events([event("web01", target="/etc/keys/a", msg="content was xyz", asked=["get_url dest=/etc/keys/a"])], "BUSY")
    assert "xyz" not in report.full(report.build(run, None, [], red), "t", red, None)


@pytest.mark.parametrize("asked", ["text", {"a": 1}, [1, None, {"x": 2}], None])
def test_an_events_file_with_other_content_is_harmless(asked):
    run, rep = built(event("web01", asked=asked))
    assert run.changes[0].asked == [] and rep.changes[0].variants[0].more == ""


def test_an_events_file_with_too_much_content_is_cut():
    ev = json.loads(event("web01", asked=["x" * 1_000_000] * 500))
    run, _ = built(json.dumps(ev))
    for asked in (run.changes[0].asked, _sanitized_event(ev, RED)["asked"], task_results([ev], RED)[0]["asked"]):
        assert len(asked) == 21 and max(map(len, asked)) == 300


def test_markup_from_the_events_file_stays_text():
    _, rep = built(event("web01", asked=["get_url url=https://e.com/<img src=x> @everyone `x`"]))
    more = rep.changes[0].variants[0].more
    assert "<img" not in more and "@everyone" not in more.replace("@\u200b", "")


@needs_ansible
def test_no_secret_in_the_stored_record(ran_events):
    """What goes to the store: the callback's own lines, each as the audit record keeps it."""
    lines = [json.loads(line) for line in ran_events.splitlines()]
    stored = json.dumps([_sanitized_event(ev, RED) for ev in lines]) + json.dumps(task_results(lines, RED))
    assert "get_url url=https://example.com/a.asc" in stored
    assert not [s for s in SECRETS if s in ran_events + stored]


def test_the_stored_record():
    ev = json.loads(event("web01", asked=["get_url dest=/a"], msg="m"))
    assert _sanitized_event(ev, RED)["asked"] == ["get_url dest=/a"]
    assert task_results([ev], RED)[0]["asked"] == ["get_url dest=/a"]
    hidden = dict(ev, no_log=True)
    assert "asked" not in _sanitized_event(hidden, RED) and "asked" not in task_results([hidden], RED)[0]


def test_galaxy_says_the_reason_first():
    out = ("Starting galaxy collection install process\n[WARNING]: " + "path " * 200 +
           "\n[ERROR]: Error when finding available api versions (HTTP Code: 503, Message: Service Unavailable)\nmore\n")
    assert _reason(out).startswith("[ERROR]: Error when finding") and "503" in _reason(out)
    assert _reason("[ERROR]: " + "x" * 900) == ("[ERROR]: " + "x" * 900)[:500]
    assert _reason("a" * 600 + "the end") == ("a" * 600 + "the end")[-500:]
    assert _reason(None) == ""
    # Nothing but the error lines, and no address with a user part.
    assert _reason("[ERROR]: from https://u:S3CR@e.com/x and https://e.com/y?t=S3CR (x)\n" + "z" * 900) == \
        "[ERROR]: from (address hidden) and https://e.com/y (x)"
