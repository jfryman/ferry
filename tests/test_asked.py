"""A changed task without a diff: the report says what the task was asked to do.

Arguments are chosen in the callback, so whatever isn't on its list must be missing from the events file itself."""
import json
import shutil
import textwrap
from types import SimpleNamespace

import pytest

from ferry import render, report
from ferry.audit import _sanitized_event, task_results
from ferry.galaxy import _reason
from ferry.results import parse_events
from ferry.runner import AnsibleRunner, RunRequest
from ferry.sanitize import Redactor
from ferry.scope import Scope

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
    ({"repo": "S3CR@example.com:repo.git"}, None),
    ({"repo": "git@example.com:org/repo.git"}, "git repo=git@example.com:org/repo.git"),
    ({"repo": "git@example.com:org/repo.git?k=S3CR"}, None),
    ({"repo": "https://u:S3CR@example.com/r.git#S3CR"}, "git repo=https://example.com/r.git"),
    ({"repo": "//u:S3CR@[::1]/x?q=S3CR"}, "git repo=//[::1]/x"),
    ({"repo": "https://u:S3/CR@example.com/r.git"}, None),  # where the user part ends isn't clear: nothing
    ({"repo": "https://u:S3?CR@example.com/r.git"}, None),
    ({"repo": "https://a.com/x https://u:S3CR@b.com/y"}, "git repo=https://a.com/x https://b.com/y"),
    ({"repo": "u:S3CR@example.com:r.git"}, None),
    ({"repo": "example.com/r.git?k=S3CR"}, None),
    ({"repo": "u:S3CR@example.com:r.git?k=S3CR"}, None),
    ({"repo": "S3CR@example.com"}, None),
    ({"repo": "/srv/git//r.git"}, "git repo=/srv/git//r.git"),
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
    ("pip", {"name": ["git+https://S3CR@e.com/x@v1"], "state": "present"}, "pip state=present"),
    # Never under another name: left out rather than cut.
    ("unarchive", {"src": "archive@2026.tar.gz", "dest": "/opt"}, "unarchive dest=/opt"),
    ("unarchive", {"src": "archive@2026:01.tar.gz", "dest": "/opt"}, "unarchive dest=/opt"),
    ("mount", {"src": "LABEL=root@node:disk", "path": "/mnt"}, "mount path=/mnt"),
    ("unarchive", {"src": "/tmp/a#1.tar", "dest": "/opt//x"}, "unarchive dest=/opt//x"),
    ("mount", {"src": "LABEL=root@node", "path": "/mnt"}, "mount path=/mnt"),
    ("mount", {"src": "nas:/export", "path": "/mnt"}, "mount src=nas:/export path=/mnt")])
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


def test_each_variant_has_its_own_lines():
    """One task that ran twice on a host, for two targets and once under no_log."""
    _, rep = built(event("web01", target="/a", asked=["get_url dest=/a"]), event("web01", target="/b", asked=["get_url dest=/b"]),
                   event("web01", no_log=True, asked=["get_url dest=/c"]))
    assert {(v.note, v.more) for v in rep.changes[0].variants} == {
        ("changed; no diff from this module (`/a`)", "- `get_url dest=/a`"),
        ("changed; no diff from this module (`/b`)", "- `get_url dest=/b`"),
        ("no_log task: changed, details hidden.", "")}


def test_details_shown_elsewhere_are_not_called_missing():
    """The same lines can stand under two headings; one is enough."""
    lines = [event(h, "Restart", role="app", groups=["compute"], asked=["service name=ONE state=restarted"]) for h in ("web01", "web02")]
    lines.append(event("web03", "Other", status="ok", changed=False, groups=["compute"]))
    run = parse_events(lines, "BUSY")
    rep = report.build(run, Scope(everything=True, reasons=[], roles={"app"}, hosts=set()), ["compute"], RED)
    assert {i.kind for i in rep.items} == {"gap"}
    seen = set()
    for budget in range(300, 2000, 10):
        body = report.comment(rep, "h", "", budget, RED, "")
        assert not ("name=ONE" in body and "only in the full report" in body), budget
        seen.add(body.count("name=ONE"))
    assert seen == {0, 1, 2}


def without_asked(lines):
    return [json.dumps({k: v for k, v in json.loads(line).items() if k != "asked"}) for line in lines]


@pytest.mark.parametrize("final", [False, True])
def test_the_new_lines_displace_nothing(final):
    """At every size: each failure message and each diff that is shown without them is shown with them."""
    failures = [f"FAILURE_{i}_" + "x" * 250 for i in range(2)]
    diffs = [{"before": "", "after": f"DIFF_{i}_" + "y" * n + "\n"} for i, n in enumerate((60, 400, 900))]
    lines = [event(f"web0{i}", f"Broken {i}", status="failed", changed=False, msg=m) for i, m in enumerate(failures)]
    lines += [event("web01", f"Write {i}", role="app", diff=[d]) for i, d in enumerate(diffs)]
    lines += [event("web01", f"Restart {i}", role=role, action="service", asked=[f"service name=ASKED{i} state=restarted"])
              for i, role in enumerate(("app", "app", "other", "other", "other"))]
    scope = Scope(everything=True, reasons=[], roles={"app"}, hosts=set())

    def comment(events, budget):
        run = parse_events(events, "BUSY")
        rep = report.build(run, scope, [], RED)
        if final:
            meta = {"v": 1, "inventory": "lab", "sha": "a" * 40, "clean": run.clean}
            return render.plan_comment("lab", "a" * 40, scope, run, meta, RED, 60000, rep=rep, report_link="", budget=budget)
        return report.comment(rep, "h", "", budget, RED, "")

    complete = counted = 0
    for budget in range(1200, 7000, 50):
        plain, asked = comment(without_asked(lines), budget), comment(lines, budget)
        for part in ("FAILURE_0_", "FAILURE_1_", "DIFF_0_", "DIFF_1_", "DIFF_2_"):
            assert (part in asked) == (part in plain), (budget, part)
        assert len(asked) <= max(budget, len(plain)), budget
        shown = sum(f"ASKED{i} " in asked for i in range(5))
        complete += shown == 5
        told = "tasks without a diff were asked to do is only in the full report" in asked
        assert not (told and shown == 5), budget
        assert told or shown == 5 or budget - len(asked) < 700, budget
        counted += told
    assert complete > 20 and counted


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
    assert run.events[0]["asked"] == run.changes[0].asked
    elsewhere = {"type": "task", "task": "x", "asked": ["x" * 1000]}
    assert "asked" not in _sanitized_event(elsewhere, RED)
    assert "asked" not in built(event("web01"), json.dumps(elsewhere))[0].events[1]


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
    out = ("Starting galaxy collection install process\n[ERROR]: Error when finding available api versions from default "
           "(https://u:S3CR@galaxy.example.com?k=S3CR) (HTTP Code: 503, Message: Service Unavailable)\n" + "path " * 200)
    assert _reason(out) == "the server answered HTTP 503 Service Unavailable. End of its output: " + out.strip()[-500:]
    assert "S3CR" not in _reason(out)


@pytest.mark.parametrize("line", ["[ERROR]: https://u:S3CR@e.com/x", "[ERROR]: u:S3CR@e.com:r.git", "[ERROR]: e.com/api?sig=S3CR",
                                  "(HTTP Code: 999, Message: x)", "(HTTP Code: S3CR, Message: x)"])
def test_galaxy_adds_no_other_text(line):
    out = line + "\n" + "z" * 1000
    assert _reason(out) == "z" * 500


@pytest.mark.parametrize("words", ["Bearer S3CR", "token=S3CR", "S3CR"])
def test_galaxy_takes_only_the_code_from_the_server(words):
    out = f"(HTTP Code: 401, Message: {words})\n" + "z" * 1000
    assert _reason(out) == "the server answered HTTP 401 Unauthorized. End of its output: " + "z" * 500


def test_galaxy_without_an_answer():
    assert _reason("a" * 600 + "the end") == ("a" * 600 + "the end")[-500:] and _reason(None) == ""
