#!/usr/bin/env python3
"""rehearse.py: two ferry images against a real, disposable GitLab, with the state in S3.

What:    a GitLab CE, a one-node Ceph, and ferry started by `ferry serve` and `ferry executor` from the images you name.
         GitLab sends the hooks. Step 1: an upgrade from the old image with an open plan. Step 2: a project with
         `scope: all` and two hosts next to a plain one, and a restart between plan and apply. Step 3: a task filter
         must not finish the change. Step 4: back to the old image, with a plan of both hosts still open.
Why:     the unit tests and the local lab have a stand-in for the code host. Only a real GitLab answers like one.
Who:     a maintainer, before a release. About 5 minutes once the images are there.
Needs:   Docker or Podman (LAB_RUNTIME chooses), git, openssl, Python 3.11, and about 5 GB of free memory for the
         containers. The processor is the host's: run it on amd64 to test the amd64 images.
Changes: only this machine. Containers, volumes and a network named rehearsal-*, removed at the end, also after an error.
         The logs stay in a temporary directory, whose path is printed.
Network: the containers can reach what the runtime lets them reach. Ports are published on 127.0.0.1 only. To keep the lab
         away from your network, make a network with a subnet of its own, closed the way you want, and name it with --network.
Secrets: every token and key is made for this run, and dies with the containers.

Usage:   deploy/local/gitlab/rehearse.py OLD_IMAGE NEW_IMAGE [--network NAME]
         example: rehearse.py ghcr.io/jfryman/ferry:v0.23.0 ghcr.io/jfryman/ferry:edge
Ends with 0 when every check passed.
"""
import argparse
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

GITLAB_IMAGE = "docker.io/gitlab/gitlab-ce:19.2.11-ce.0"  # 19.2 is the version whose hooks the tests have
CEPH_IMAGE = "quay.io/ceph/ceph:v20.2.4"
START_CEPH = Path(__file__).resolve().parents[1] / "s3/start-ceph.sh"

GITLAB, CEPH = "rehearsal-gitlab", "rehearsal-ceph"
FERRY_ADDRESS = "rehearsal-ferry"  # every copy of ferry answers under this name, one after the other
# Fixed places in the network, and every container gets the names in its /etc/hosts. Rootless Podman can be without DNS.
PLACES = {GITLAB: 101, CEPH: 102, FERRY_ADDRESS: 103}
PROJECT = "/projects/example%2Fansible"
STATE_BUCKET, AUDIT_BUCKET = "rehearsal-state", "rehearsal-audit"
ACCESS_KEY, SECRET_KEY = "REHEARSAL" + secrets.token_hex(3).upper(), secrets.token_hex(16)
WEBHOOK_SECRET = secrets.token_hex(16)

GITLAB_SETTINGS = f"""
external_url 'http://{GITLAB}'
puma['worker_processes'] = 0
sidekiq['concurrency'] = 5
postgresql['shared_buffers'] = '128MB'
prometheus_monitoring['enable'] = false
registry['enable'] = false
gitlab_kas['enable'] = false
gitlab_rails['usage_ping_enabled'] = false
"""

# ---- what the project on GitLab has -----------------------------------------------------------------

CONFIGURATION = """inventories:
- {name: homelab, path: inventories/homelab}
apply: {max_plan_age_hours: 24, min_approvals: 1}
playbooks:
- {name: database, path: database.yml%s}
- {name: note, path: note.yml}
"""
PLAIN, SCOPE_ALL = CONFIGURATION % "", CONFIGURATION % ", scope: all"
INVENTORY = """all:
  vars: {ansible_connection: local, ansible_python_interpreter: /usr/local/bin/python}
  children: {primary: {hosts: {host-1: }}, replica: {hosts: {host-2: }}}
"""
# The second play needs what the first one finds out on the other host.
DATABASE = """- hosts: primary
  gather_facts: false
  tasks:
  - name: Find out the capacity
    ansible.builtin.set_fact: {capacity: "{{ example | default('none') }}"}
    tags: [always]
  - name: Write the primary's file
    ansible.builtin.copy: {dest: /run/ferry/primary.txt, content: "{{ capacity }}"}
- hosts: replica
  gather_facts: false
  tasks:
  - name: Write the replica's file with the primary's capacity
    ansible.builtin.copy: {dest: /run/ferry/replica.txt, content: "{{ hostvars['host-1'].capacity }}"}
    tags: [replica]
"""
NOTE = """- hosts: primary
  gather_facts: false
  tasks:
  - name: Write the note
    ansible.builtin.copy: {dest: /run/ferry/note.txt, content: "{{ example | default('none') }}"}
"""


class Lab:
    """What this run has made, and its results."""
    network, subnet = "rehearsal-net", "172.30.77.0/24"
    own_network = True
    work = Path(tempfile.mkdtemp(prefix="ferry-rehearsal-"))
    containers, volumes = [], []
    failures = 0
    port = 0  # GitLab's, on 127.0.0.1
    tokens = {}  # root, operator, author, reviewer, ferry
    hooks_from = 0.0
    change, commit = 0, ""  # the open merge request and its head


# ---- helpers ----------------------------------------------------------------------------------------

def container_runtime():
    """docker or podman; LAB_RUNTIME decides, as in the local lab."""
    chosen = os.environ.get("LAB_RUNTIME") or next((name for name in ("docker", "podman") if shutil.which(name)), None)
    if not chosen or not shutil.which(chosen):
        sys.exit("the rehearsal needs docker or podman")
    return chosen


RUNTIME = container_runtime()


def docker(*arguments, check=True):
    answer = subprocess.run([RUNTIME, *map(str, arguments)], capture_output=True, text=True)
    if check and answer.returncode:
        raise RuntimeError(f"{RUNTIME} {arguments[0]} failed: {answer.stderr.strip()[-600:]}")
    return answer.stdout.strip()


def on_network(name=None):
    """The options that put a container on the lab's network, and at its fixed place when it has one."""
    addresses = {host: str(Lab.subnet[place]) for host, place in PLACES.items()}
    options = ["--network", Lab.network]
    for host, place in addresses.items():
        options += ["--add-host", f"{host}:{place}"]
    return options + (["--ip", addresses[name]] if name else [])


def read_subnet():
    """The network's IPv4 subnet, as Docker or Podman tells it."""
    details = json.loads(docker("network", "inspect", Lab.network))[0]
    rows = (details.get("IPAM") or {}).get("Config") or details.get("subnets") or []
    for row in rows:
        subnet = ipaddress.ip_network(row.get("Subnet") or row.get("subnet"))
        if subnet.version == 4 and subnet.num_addresses > max(PLACES.values()) + 1:
            return subnet
    sys.exit(f"STOP: the network {Lab.network} needs an IPv4 subnet with at least {max(PLACES.values()) + 2} addresses")


def git(*arguments):
    done = subprocess.run(["git", "-C", str(Lab.work / "source"), "-c", "commit.gpgsign=false", "-c", "user.name=lab",
                           "-c", "user.email=lab@example.com", *arguments], capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"git {arguments[0]}: {done.stderr.strip()}")
    return done.stdout.strip()


def expect(description, wanted, actual):
    """Print ok or FAILED for one comparison, and count the failures."""
    Lab.failures += wanted != actual
    print(f"ok      {description} ({actual})" if wanted == actual else
          f"FAILED  {description}: wanted {wanted!r}, got {actual!r}", flush=True)


def wait(description, function, seconds=120):
    """Call the function until it returns something true, and return that."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = function()
        if value:
            return value
        time.sleep(0.5)
    raise RuntimeError(f"timed out after {seconds}s waiting for: {description}")


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def read(url):
    """(status, text). A refused connection is status 0."""
    try:
        with urllib.request.urlopen(url, timeout=15) as answer:
            return answer.status, answer.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(errors="replace")
    except OSError:
        return 0, ""


def gitlab(method, path, data=None, who="root"):
    """One API call as one of the lab's users. Anything but a success is an error."""
    call = urllib.request.Request(f"http://127.0.0.1:{Lab.port}/api/v4{path}", method=method,
                                  data=None if data is None else json.dumps(data).encode(),
                                  headers={"PRIVATE-TOKEN": Lab.tokens[who], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(call, timeout=60) as answer:
            text = answer.read()
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"GitLab: {method} {path} answered {error.code}: {error.read().decode(errors='replace')[:400]}") from None
    return json.loads(text) if text else None


# ---- S3 ---------------------------------------------------------------------------------------------

def curl(container, *arguments):
    """The HTTP status that curl gets inside a container."""
    return subprocess.run([RUNTIME, "exec", container, "curl", "--silent", "--insecure", "--output", "/dev/null",
                           "--write-out", "%{http_code}", *arguments], capture_output=True, text=True).stdout


def start_ceph():
    """A one-node Ceph in memory, with its S3 gateway behind TLS and a CA that is good for two days."""
    def openssl(*arguments):
        subprocess.run(["openssl", *arguments], cwd=Lab.work, check=True, capture_output=True)
    new_key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    openssl("req", "-x509", *new_key, "-keyout", "ca.key", "-out", "ca.crt", "-days", "2", "-subj", "/CN=rehearsal-ca",
            "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign")
    openssl("req", *new_key, "-keyout", "tls.key", "-out", "tls.csr", "-subj", f"/CN={CEPH}")
    (Lab.work / "tls.ext").write_text(f"subjectAltName=DNS:{CEPH}\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n"
                                      "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
    openssl("x509", "-req", "-in", "tls.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-days", "2",
            "-extfile", "tls.ext", "-out", "tls.crt")
    (Lab.work / "tls.pem").write_text((Lab.work / "tls.crt").read_text() + (Lab.work / "tls.key").read_text())
    Lab.containers.append(CEPH)
    docker("run", "--detach", "--name", CEPH, *on_network(CEPH), "--volume", f"{START_CEPH}:/start-ceph.sh:ro",
           "--volume", f"{Lab.work}/tls.pem:/tls.pem:ro", "--entrypoint", "bash", CEPH_IMAGE, "/start-ceph.sh")

    wait("Ceph's gateway", lambda: curl(CEPH, "https://localhost:8443/") == "200", 180)
    docker("exec", CEPH, "radosgw-admin", "user", "create", "--uid=rehearsal", "--display-name=rehearsal",
           f"--access-key={ACCESS_KEY}", f"--secret-key={SECRET_KEY}")


def make_buckets():
    """With the curl in GitLab's container: the one in Ceph's is too old to sign a request to another port."""
    for bucket in (STATE_BUCKET, AUDIT_BUCKET):
        status = curl(GITLAB, "--aws-sigv4", "aws:amz:us-east-1:s3", "--user", f"{ACCESS_KEY}:{SECRET_KEY}", "--request", "PUT",
                      f"https://{CEPH}:8443/{bucket}")
        if status != "200":
            raise RuntimeError(f"creating {bucket} answered {status}")


# ---- GitLab -----------------------------------------------------------------------------------------

def start_gitlab():
    Lab.port = free_port()
    Lab.containers.append(GITLAB)
    docker("run", "--detach", "--name", GITLAB, *on_network(GITLAB), "--ipc", "private", "--shm-size", "256m",
           "--publish", f"127.0.0.1:{Lab.port}:80", "--env", f"GITLAB_OMNIBUS_CONFIG={GITLAB_SETTINGS}", GITLAB_IMAGE)
    began = time.monotonic()
    wait("GitLab", lambda: read(f"http://127.0.0.1:{Lab.port}/users/sign_in")[0] == 200, 900)
    # The first token can only be made inside. All else goes through the API.
    Lab.tokens["root"] = "glpat-" + secrets.token_hex(10)
    docker("exec", GITLAB, "gitlab-rails", "runner",
           "token = User.find_by_username('root').personal_access_tokens.build(name: 'lab', scopes: ['api'], "
           f"expires_at: 2.days.from_now); token.set_token('{Lab.tokens['root']}'); token.save!")
    gitlab("PUT", "/application/settings", {"allow_local_requests_from_web_hooks_and_services": True})
    Lab.hooks_from = time.monotonic() + 70  # GitLab's background process caches its settings for a minute
    print(f"        GitLab {gitlab('GET', '/version')['version']}, up after {time.monotonic() - began:.0f}s", flush=True)


def make_project():
    """A project, three people with their own tokens, and ferry's project access token."""
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 2 * 86400))
    group = gitlab("POST", "/groups", {"name": "example", "path": "example"})
    gitlab("POST", "/projects", {"name": "ansible", "path": "ansible", "namespace_id": group["id"], "default_branch": "main"})
    for name, level in (("operator", 40), ("author", 30), ("reviewer", 30)):
        person = gitlab("POST", "/users", {"username": name, "name": name, "email": f"{name}@example.com",
                                           "password": secrets.token_urlsafe(24), "skip_confirmation": True})
        gitlab("POST", f"{PROJECT}/members", {"user_id": person["id"], "access_level": level})
        Lab.tokens[name] = gitlab("POST", f"/users/{person['id']}/impersonation_tokens",
                                  {"name": "lab", "scopes": ["api", "write_repository"], "expires_at": day})["token"]
    Lab.tokens["ferry"] = gitlab("POST", f"{PROJECT}/access_tokens",
                                 {"name": "ferry", "scopes": ["api"], "access_level": 30, "expires_at": day})["token"]
    subprocess.run(["git", "init", "--quiet", "--initial-branch", "main", str(Lab.work / "source")], check=True)
    (Lab.work / "source/inventories/homelab/host_vars").mkdir(parents=True)
    set_main(PLAIN, {"database.yml": DATABASE, "note.yml": NOTE, "inventories/homelab/hosts.yml": INVENTORY})


def address(who):
    return f"http://oauth2:{Lab.tokens[who]}@127.0.0.1:{Lab.port}/example/ansible.git"


def set_main(configuration, files=None):
    for name, text in {"ferry.yaml": configuration, **(files or {})}.items():
        (Lab.work / "source" / name).write_text(text)
    git("add", "--all")
    git("commit", "--quiet", "--message", "Configuration")
    git("push", "--quiet", address("operator"), "main")


def push_change():
    Lab.commit = git("rev-parse", "HEAD")
    git("push", "--quiet", address("author"), f"HEAD:refs/heads/{git('branch', '--show-current')}")


def open_change(value):
    """A merge request that changes one variable of the first host."""
    git("switch", "--quiet", "--create", f"change-{value}", "main")
    (Lab.work / "source/inventories/homelab/host_vars/host-1.yml").write_text(f"example: {value}\n")
    git("add", "--all")
    git("commit", "--quiet", "--message", f"Set {value}")
    push_change()

    def create():
        """None as long as GitLab doesn't know the branch: it takes note of a push in the background."""
        try:
            return gitlab("POST", f"{PROJECT}/merge_requests", {"source_branch": f"change-{value}", "target_branch": "main",
                                                               "title": f"Set {value}"}, "author")["iid"]
        except RuntimeError as error:
            if '"source_branch":["does not exist"]' not in str(error):
                raise
    Lab.change = wait("GitLab to know the pushed branch", create, 60)


def approve():
    gitlab("POST", f"{PROJECT}/merge_requests/{Lab.change}/approve", {"sha": Lab.commit}, "reviewer")


def merge(ferry):
    """Merge as a person does, and wait until GitLab's hook has made ferry free the lock."""
    path = f"{PROJECT}/merge_requests/{Lab.change}"
    wait("GitLab to call it mergeable", lambda: gitlab("GET", path)["detailed_merge_status"] == "mergeable", 60)
    expect("ferry has the lock before the merge", 1, ferry.metric("ferry_locks_held"))
    gitlab("PUT", path + "/merge", {"sha": Lab.commit}, "operator")
    wait("the merge to free the lock", lambda: ferry.metric("ferry_locks_held") == 0, 60)
    git("switch", "--quiet", "main")
    git("pull", "--quiet", "--ff-only", address("operator"), "main")


def status(kind):
    """The newest ferry/plan or ferry/apply status of the inventory, as GitLab has it."""
    rows = gitlab("GET", f"{PROJECT}/repository/commits/{Lab.commit}/statuses?all=true&per_page=100")
    rows = [row for row in rows if row["name"] == f"ferry/{kind}: homelab"]
    return max(rows, key=lambda row: row["id"])["status"] if rows else None


def hosts_of(playbook):
    """How many hosts had a result in the newest plan of this project, from the record in ferry's note."""
    notes = gitlab("GET", f"{PROJECT}/merge_requests/{Lab.change}/notes?sort=desc&per_page=100")
    for body in (note["body"] for note in notes if note["body"]):
        found = re.search(r"ferry:plan ({.*})", body.splitlines()[-1])
        if found and json.loads(found[1]).get("playbook") == playbook:
            return json.loads(found[1])["counts"]["hosts"]


def deliveries():
    """After an error: what GitLab sent to ferry, and what it got back."""
    for hook in gitlab("GET", f"{PROJECT}/hooks"):
        print(f"hook: {hook.get('alert_status')}")
        for event in gitlab("GET", f"{PROJECT}/hooks/{hook['id']}/events?per_page=20"):
            print(f"  {event['created_at']} {event['trigger']} -> {event['response_status']} {str(event['response_body']).strip()[:150]}")


# ---- ferry ------------------------------------------------------------------------------------------

class Ferry:
    """One copy of ferry, the service and its executor, from one image. Its settings are an operator's."""
    copies = 0

    def __init__(self, image):
        Ferry.copies += 1
        self.name = f"rehearsal-ferry-{Ferry.copies}"
        self.executor = self.name + "-executor"
        checkouts, shared, port = self.name + "-work", self.name + "-socket", free_port()
        self.url = f"http://127.0.0.1:{port}"
        settings = {
            "FERRY_VCS": "gitlab", "FERRY_GITLAB_URL": f"http://{GITLAB}", "FERRY_GITLAB_PROJECT": "example/ansible",
            "FERRY_GITLAB_TOKEN": Lab.tokens["ferry"], "FERRY_WEBHOOK_SECRET": WEBHOOK_SECRET, "FERRY_COMMIT_STATUS": "1",
            "FERRY_S3_ENDPOINT": f"https://{CEPH}:8443", "FERRY_S3_STATE_BUCKET": STATE_BUCKET,
            "FERRY_S3_AUDIT_BUCKET": AUDIT_BUCKET, "FERRY_S3_ACCESS_KEY_ID": ACCESS_KEY, "FERRY_S3_SECRET_KEY": SECRET_KEY,
            "FERRY_S3_CA_FILE": "/ca.crt", "FERRY_JOB_TIMEOUT_MINUTES": "45", "FERRY_AUDIT_URL": "http://127.0.0.1:1",
            "FERRY_AUDIT_PORT": "8081", "FERRY_AUDIT_AUTH": "header", "FERRY_AUDIT_USER_HEADER": "X-Lab-User",
            "FERRY_EXECUTOR_SOCKET": "/run/ferry/executor.sock", "FERRY_WORKDIR": "/work"}
        environment = Lab.work / f"{self.name}.env"
        environment.touch(mode=0o600)
        environment.write_text("".join(f"{key}={value}\n" for key, value in settings.items()))
        for volume, place in ((checkouts, "/work"), (shared, "/run/ferry")):
            Lab.volumes.append(volume)
            docker("volume", "create", volume)
            docker("run", "--rm", "--user", "0", "--network", "none", "--entrypoint", "chmod",
                   "--volume", f"{volume}:{place}", image, "0777", place)
        Lab.containers.extend([self.name, self.executor])
        # Two users, as in production: the one that runs the playbooks can't read the service's secrets.
        docker("run", "--detach", "--name", self.executor, *on_network(), "--user", "10002:10002",
               "--env", "FERRY_WORKDIR=/work", "--env", "FERRY_EXECUTOR_SOCKET=/run/ferry/executor.sock", "--env", "HOME=/tmp",
               "--volume", f"{checkouts}:/work:ro", "--volume", f"{shared}:/run/ferry", image, "executor")
        wait("the executor's socket", lambda: self.file("executor.sock", "test -S") == "yes", 30)
        docker("run", "--detach", "--name", self.name, *on_network(FERRY_ADDRESS),
               "--user", "10001:10001", "--env-file", environment, "--publish", f"127.0.0.1:{port}:8080",
               "--volume", f"{Lab.work}/ca.crt:/ca.crt:ro", "--volume", f"{checkouts}:/work",
               "--volume", f"{shared}:/run/ferry", image, "serve")
        wait(f"{self.name} to be ready", lambda: read(self.url + "/readyz")[0] == 200, 240)

    def file(self, name, test=None):
        """A file that a playbook wrote, or "absent". With a test: "yes" or "absent"."""
        path = f"/run/ferry/{name}"
        return docker("exec", self.executor, "sh", "-c", f"({f'{test} {path} && echo yes' if test else f'cat {path}'}) 2>/dev/null || echo absent")

    def files(self):
        return tuple(self.file(f"{name}.txt") for name in ("primary", "replica", "note"))

    def metric(self, name):
        for line in read(self.url + "/metrics")[1].splitlines():
            if line.startswith(name + " "):
                return int(float(line.split()[1]))

    def jobs(self):
        return json.loads(read(self.url + "/jobs")[1])["jobs"]

    def run(self, words):
        """Comment `/ferry WORDS` on the merge request, wait for the job, and return (result, cause)."""
        before = {row["id"] for row in self.jobs()}
        gitlab("POST", f"{PROJECT}/merge_requests/{Lab.change}/notes", {"body": f"/ferry {words} --sha {Lab.commit}"}, "operator")
        job = wait(words, lambda: next((row for row in self.jobs() if row["id"] not in before and row["action"] == words.split()[0]), None), 180)
        return job["result"], job["cause"]

    def planned_by_itself(self):
        """Wait for the plan that GitLab's merge request hook started, and return its result."""
        return wait("the automatic plan", lambda: next((row["result"] for row in self.jobs() if row["action"] == "plan"
                                                        and Lab.commit.startswith(row["sha"] or "-")), None), 180)

    def stop(self):
        docker("stop", "--time", "120", self.name)
        expect(f"{self.name} stops cleanly", "0", docker("inspect", self.name, "--format", "{{.State.ExitCode}}"))
        docker("stop", "--time", "10", self.executor)


# ---- the rehearsal ----------------------------------------------------------------------------------

OK, NO_APPROVAL, NOTHING = ("ok", None), ("refused", "approval_missing"), ("absent",) * 3


def rehearse(old_image, new_image):
    start_ceph()
    start_gitlab()
    make_buckets()
    make_project()

    print("Step 1: the old version plans a merge request by itself; upgrade; approval, apply, merge", flush=True)
    old = Ferry(old_image)
    gitlab("POST", f"{PROJECT}/hooks", {"url": f"http://{FERRY_ADDRESS}:8080/webhook", "token": WEBHOOK_SECRET, "push_events": False,
                                       "note_events": True, "merge_requests_events": True, "enable_ssl_verification": False})
    time.sleep(max(0, Lab.hooks_from - time.monotonic()))
    open_change("first")
    expect("the automatic plan", "ok", old.planned_by_itself())
    old.stop()
    new = Ferry(new_image)
    expect("without an approval, an apply is refused", NO_APPROVAL, new.run("apply"))
    approve()
    expect("the apply of the old version's plans", OK, new.run("apply"))
    expect("GitLab shows the apply as done", "success", status("apply"))
    merge(new)

    print("Step 2: scope: all, and a restart between plan and apply", flush=True)
    set_main(SCOPE_ALL)
    open_change("second")
    expect("the automatic plan", "ok", new.planned_by_itself())
    expect("the project with scope: all has both hosts, the plain one its own", (2, 1), (hosts_of("database"), hosts_of("note")))
    expect("GitLab shows the plan as good", "success", status("plan"))
    approve()
    new.stop()
    again = Ferry(new_image)
    expect("the apply after the restart", OK, again.run("apply"))
    expect("both hosts and the note have the value", ("second",) * 3, again.files())
    expect("GitLab shows the apply as done", "success", status("apply"))

    print("Step 3: a task filter never finishes the change", flush=True)
    expect("a plan with --tags", OK, again.run("plan -p database --tags replica"))
    expect("GitLab shows the plan as not enough", "failed", status("plan"))
    expect("its apply runs", OK, again.run("apply -p database"))
    expect("GitLab shows the apply as not enough", "failed", status("apply"))
    expect("a full plan", OK, again.run("plan -p database"))
    expect("its apply", OK, again.run("apply -p database"))
    expect("GitLab shows the apply as done", "success", status("apply"))
    merge(again)

    print("Step 4: back to the old version, with a plan of both hosts still open", flush=True)
    open_change("third")
    expect("the automatic plan", "ok", again.planned_by_itself())
    approve()
    again.stop()
    strict = Ferry(old_image)
    expect("with a key that it doesn't know, it does nothing", "error", strict.run("apply")[0])
    expect("nothing ran", NOTHING, strict.files())
    strict.stop()
    git("switch", "--quiet", "main")
    set_main(PLAIN)
    back = Ferry(old_image)
    expect("without the key, the open plan doesn't count", "refused", back.run("apply")[0])
    expect("nothing ran", NOTHING, back.files())
    git("switch", "--quiet", "change-third")
    git("merge", "--quiet", "--no-edit", "main")
    push_change()
    expect("a push is planned by itself", "ok", back.planned_by_itself())
    expect("with the old version's own scope", 1, hosts_of("database"))
    # GitLab's free edition keeps an approval when somebody pushes. ferry must not count it for the new commit.
    kept = gitlab("GET", f"{PROJECT}/merge_requests/{Lab.change}/approvals")["approved_by"]
    expect("GitLab still has the approval of the commit before", ["reviewer"], [row["user"]["username"] for row in kept])
    expect("ferry doesn't count it", NO_APPROVAL, back.run("apply"))
    gitlab("POST", f"{PROJECT}/merge_requests/{Lab.change}/unapprove", {}, "reviewer")
    approve()
    expect("the apply", OK, back.run("apply"))
    expect("GitLab shows the apply as done", "success", status("apply"))
    merge(back)
    expect("GitLab could deliver its hooks to the end", "executable", gitlab("GET", f"{PROJECT}/hooks")[0]["alert_status"])
    back.stop()


def save_logs():
    for name in Lab.containers:
        text = subprocess.run([RUNTIME, "logs", name], capture_output=True, text=True)
        (Lab.work / f"{name}.log").write_text(text.stdout + text.stderr)
    print(f"logs: {Lab.work}")


def remove_everything():
    docker("rm", "--force", "--volumes", *Lab.containers, check=False)
    for volume in Lab.volumes:
        docker("volume", "rm", "--force", volume, check=False)
    if Lab.own_network:
        docker("network", "rm", Lab.network, check=False)
    for secret in (*Lab.work.glob("*.env"), *Lab.work.glob("*.key"), Lab.work / "tls.pem"):
        secret.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("old_image")
    parser.add_argument("new_image")
    parser.add_argument("--network", help="an existing network with a subnet of its own, for example one that can't reach yours")
    options = parser.parse_args()
    if docker("ps", "--all", "--quiet", "--filter", "name=^rehearsal-"):
        sys.exit("STOP: containers named rehearsal-* are there already. Another run? Else remove them first.")
    Lab.work.chmod(0o755)  # the containers' users read the CA from it
    if options.network:
        Lab.network, Lab.own_network = options.network, False
    else:
        docker("network", "create", "--subnet", Lab.subnet, Lab.network)
    try:
        Lab.subnet = read_subnet()
        for image in (options.old_image, options.new_image):
            if subprocess.run([RUNTIME, "image", "inspect", image], capture_output=True).returncode:
                docker("pull", "--quiet", image)
            print(f"{docker('image', 'inspect', image, '--format', '{{.Architecture}}')} image in {RUNTIME}: {image}", flush=True)
        rehearse(options.old_image, options.new_image)
    except Exception:
        if "root" in Lab.tokens:
            deliveries()
        raise
    finally:
        save_logs()
        remove_everything()
    print(f"{Lab.failures} check(s) failed" if Lab.failures else "all checks passed")
    sys.exit(1 if Lab.failures else 0)


if __name__ == "__main__":
    main()
