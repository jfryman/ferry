"""Local operator driver: identity to service; playbooks get only this run's credentials."""
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .ssh import host_key_env, MAX_KNOWN_HOSTS
from .run_tags import validate_tags
from . import limits
from .runner import ferry_ansible_env, AnsibleRunner, CompletionEvidence
from .results import parse_file
from .sanitize import Redactor
from . import config
from .api import check_requirements, ssh_key_type, ContractError
from .sshkeys import keygen_command


class OperatorError(RuntimeError):
    pass


def refusal_reason(err):
    """The service's short JSON `error` text (#67); None for anything else (a proxy's page)."""
    try:
        if 'application/json' not in (err.headers.get('Content-Type') or ''):
            return None
        text = json.loads(err.read(65536)).get('error')
    except Exception:
        return None
    if not isinstance(text, str):
        return None
    text = ' '.join(''.join(c if c.isprintable() else ' ' for c in text).split())
    commands = re.findall(r'`(ferry run --release [A-Za-z0-9_.-]{1,100} --code [0-9a-f]{8} --reason TEXT)`', text)
    short = text[:300]
    # Keep bounded context without cutting the command that makes recovery possible.
    for command in dict.fromkeys(commands[:8]):
        if command not in short:
            short += ' Recovery: ' + command
    return short or None


def git(repo, *args):
    p = subprocess.run(['git', *args], cwd=repo, capture_output=True, text=True, timeout=60)
    if p.returncode:
        raise OperatorError('git verification failed')
    return p.stdout.strip()


def verified_sha(repo):
    if git(repo, 'status', '--porcelain', '--untracked-files=all'):
        raise OperatorError('refusing dirty tree (including untracked files)')
    sha = git(repo, 'rev-parse', 'HEAD')
    # Fetch freshly: stale remote-tracking branches are not evidence of a published commit.
    git(repo, 'fetch', '--prune', 'origin')
    if not git(repo, 'branch', '-r', '--contains', sha, '--list', 'origin/*'):
        raise OperatorError('HEAD is not on origin')
    return sha


def run(args):
    try:
        tags = validate_tags(getattr(args, 'tags', None))
        skip_tags = validate_tags(getattr(args, 'skip_tags', None))
    except ValueError as e:
        raise OperatorError(str(e)) from None
    if limits.problem(getattr(args, 'limit', None)):
        raise OperatorError("invalid --limit: " + limits.problem(getattr(args, 'limit', None)))
    repo = Path(args.repo).resolve()
    url = args.service.rstrip('/')
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.query or parsed.fragment:
        raise OperatorError('invalid service URL')
    if parsed.scheme != 'https' and parsed.hostname not in ('localhost', '127.0.0.1', '::1') and not args.insecure_http:
        raise OperatorError('HTTPS required (local lab: --insecure-http)')
    releasing = getattr(args, 'release', None)
    if releasing:
        if (getattr(args, 'playbook', None) or getattr(args, 'apply', False)
                or getattr(args, 'inventory', None) or getattr(args, 'limit', None)
                or tags is not None or skip_tags is not None):
            raise OperatorError('--release cannot be combined with a playbook or run selection')
        if not isinstance(args.reason, str) or not args.reason.strip():
            raise OperatorError('--release requires --reason')
    elif getattr(args, 'unverified', False) or getattr(args, 'code', None):
        raise OperatorError('--unverified and --code require --release')
    try:
        if releasing:
            contract = check_requirements('release', args)
        else:
            contract = check_requirements('run', args)
            key_type = ssh_key_type(contract)
    except ContractError as error:
        raise OperatorError(str(error)) from None
    command = shlex.split(args.token_command)
    if not command:
        raise OperatorError('empty token command')

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None  # Never forward bearer credentials to a redirected URL.
    opener = urllib.request.build_opener(NoRedirect())

    def request(path, data):
        # No shell, no token in argv, no credential subprocess output on errors.
        try:
            p = subprocess.run(command, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            raise OperatorError('identity token command failed') from None
        if p.returncode or not p.stdout.strip():
            raise OperatorError('identity token command failed')
        token = p.stdout.strip()
        req = urllib.request.Request(url + path, data=json.dumps(data).encode(), method='POST',
            headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        try:
            with opener.open(req, timeout=10) as resp:
                return json.loads(resp.read(1024 * 1024))
        except urllib.error.HTTPError as e:
            # Service error text is intentionally small and credential-free, but do not trust a proxy's.
            reason = refusal_reason(e)
            raise OperatorError(f'service refused request (HTTP {e.code})' + (f': {reason}' if reason else '')) from None
        except Exception:
            raise OperatorError('service request failed') from None

    if releasing:
        request('/api/runs/release', dict(inventory=releasing, code=getattr(args, 'code', None), reason=args.reason,
                                        unverified=getattr(args, 'unverified', False)))
        print('ferry run: inventory block released', flush=True)
        return 0
    if not getattr(args, 'playbook', None):
        raise OperatorError('a playbook is required unless --release is used')
    sha = verified_sha(repo)
    playbook = (repo / args.playbook).resolve()
    if not playbook.is_relative_to(repo) or not playbook.is_file():
        raise OperatorError('playbook must be inside the clean repository')

    stop = threading.Event()
    lease_failed = threading.Event()
    proc = None
    run_id = None
    renewer = None
    ok = False
    ended = False
    launched = False  # from right before Popen on: an interrupt inside Popen can leave a process nobody holds
    killed = threading.Event()
    counts, changed = {}, []
    old_handlers = {}
    reader = None
    evidence = None

    def interrupted(signum, frame):
        raise KeyboardInterrupt()

    def terminate():
        if proc is not None and proc.poll() is None:
            killed.set()
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            except ProcessLookupError:
                pass

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.signal(sig, interrupted)
        with tempfile.TemporaryDirectory(prefix='ferry-run-') as temp:
            tmp = Path(temp)
            os.chmod(tmp, 0o700)
            resolved = None
            selected_inventory = None
            if args.limit is not None:
                cfg = config.load(repo / 'ferry.yaml')
                try:
                    selected_inventory = cfg.inventory(args.inventory)
                except KeyError:
                    raise OperatorError('unknown inventory') from None
                if not (repo / selected_inventory.path).resolve().is_relative_to(repo):
                    raise OperatorError('inventory outside repository')
                env = {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in os.environ}
                (tmp / 'ansible.cfg').write_text('[defaults]\n')
                env.update(HOME=str(tmp), ANSIBLE_CONFIG=str(tmp / 'ansible.cfg'))
                runner = AnsibleRunner(repo, cfg.guard.busy_marker, env=env, inherit_env=False,
                                       timeout=60, echo=lambda line: None)
                resolved = limits.resolve(runner, selected_inventory.path, args.limit, None,
                                          selected_inventory.name)
                if resolved.refusal:
                    if 'matches no host' in resolved.refusal:
                        raise OperatorError('the limit matches no host in the selected inventory; nothing was run')
                    raise OperatorError('could not resolve limit with Ansible; nothing was run')
                try:
                    limits.validate_hosts(resolved.hosts)
                except ValueError:
                    raise OperatorError('resolved limit exceeds supported host bounds; nothing was run') from None
            key = tmp / key_type.file_name
            try:
                subprocess.run(keygen_command(key_type, str(key)),
                               check=True, capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.SubprocessError) as e:
                # (#68) e.g. "No user exists for uid ...": ssh needs a passwd entry for this uid too.
                detail = (getattr(e, 'stderr', None) or str(e)).strip().splitlines()[-1:] or ['']
                code = getattr(e, 'returncode', None)
                raise OperatorError(f"couldn't generate a key (ssh-keygen"
                                    + (f" exit {code}" if code is not None else "") + f"): {detail[0][:200]}") from None
            try:
                payload = dict(inventory=args.inventory, limit=args.limit, tags=tags,
                    mode='apply' if args.apply else 'check', sha=sha, reason=getattr(args, 'reason', None), playbook=playbook.relative_to(repo).as_posix(), public_key=key.with_suffix('.pub').read_text())
                if resolved is not None:
                    payload["limit_hosts"] = resolved.hosts
                    payload["limit_inventory_path"] = selected_inventory.path
                    payload["inventory"] = selected_inventory.name
                if skip_tags is not None:
                    payload['skip_tags'] = skip_tags
                result = request("/api/runs", payload)
                run_id = result['run_id']
                if tags is not None and result.get('tags') != tags:
                    raise OperatorError('service did not record --tags (upgrade the service); not running')
                if skip_tags is not None and result.get('skip_tags') != skip_tags:
                    raise OperatorError('service did not record --skip-tags (upgrade the service); not running')
                if resolved is not None and (result.get('limit_hosts') != resolved.hosts
                        or result.get('inventory_path') != selected_inventory.path):
                    raise OperatorError('service did not confirm checked --limit; not running')
                # Mandatory negotiated response: pins come from the service's trusted branch,
                # never from this operator's (possibly non-default) checkout.
                if "known_hosts" not in result:
                    raise OperatorError('service did not return trusted host keys; not running')
                host_keys = result['known_hosts']
                if host_keys is not None:
                    if (not isinstance(host_keys, str) or not host_keys.strip()
                            or len(host_keys.encode('utf-8')) > MAX_KNOWN_HOSTS):
                        raise OperatorError('invalid trusted host keys; not running')
                    if getattr(args, 'no_host_key_checking', False):
                        raise OperatorError('--no-host-key-checking conflicts with configured ssh.known_hosts')
                print(f'ferry run: {run_id} ({"apply" if args.apply else "check"})', flush=True)
                key.with_name(key.name + '-cert.pub').write_text(result['certificate'])
                vault = tmp / 'vault-password'
                # Private directory and owner-only file from the first byte.
                with os.fdopen(os.open(vault, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                               'w') as password_file:
                    password_file.write(result['vault_password'])
                expires = [result['lease_expires_at']]
                def lease():
                    while not stop.wait(max(0.1, min(30, (expires[0]-time.time()) / 3))):
                        try:
                            answer = request(f'/api/runs/{run_id}/lease', {})
                            expires[0] = answer['lease_expires_at']
                            if expires[0] <= time.time():
                                raise OperatorError('lease expired')
                        except Exception:
                            lease_failed.set()
                            terminate()
                            return
                renewer = threading.Thread(target=lease, daemon=True)
                renewer.start()
                # No inherited SSH agent, OpenBao token, vault configuration, Ansible plugins or service env.
                env = {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in os.environ}
                env.update(HOME=str(tmp), ANSIBLE_PRIVATE_KEY_FILE=str(key),
                    ANSIBLE_SSH_CONTROL_PATH_DIR=str(tmp / 'cp'),
                    ANSIBLE_SSH_ARGS='-o IdentitiesOnly=yes -o ControlMaster=auto -o ControlPersist=30s',
                    ANSIBLE_HOST_KEY_CHECKING='False' if getattr(args, 'no_host_key_checking', False) else 'True')
                if result.get('ssh_user'):
                    env['ANSIBLE_REMOTE_USER'] = result['ssh_user']
                if result['vault_password']:
                    env['ANSIBLE_VAULT_PASSWORD_FILE'] = str(vault)
                if host_keys is not None:
                    pinned = tmp / 'known_hosts'
                    pinned.write_bytes(host_keys.encode('utf-8'))
                    env.update(host_key_env(pinned))
                known = Path.home() / '.ssh' / 'known_hosts'
                if known.is_file():
                    (tmp / '.ssh').mkdir(mode=0o700)
                    (tmp / '.ssh' / 'known_hosts').write_bytes(known.read_bytes())
                events = tmp / 'events.jsonl'
                evidence = CompletionEvidence(events)
                env.update(ferry_ansible_env(env, str(events)))
                inventory = result['inventory_path']
                if not (repo / inventory).resolve().is_relative_to(repo):
                    raise OperatorError('inventory outside repository')
                cmd = ['ansible-playbook', '-i', inventory, str(playbook)]
                if not args.apply:
                    cmd += ['--check', '--diff']
                if args.limit:
                    cmd += ['--limit', args.limit]
                if tags is not None:
                    cmd += ['--tags', tags]
                if skip_tags is not None:
                    cmd += ['--skip-tags', skip_tags]
                cfg = config.load(repo / 'ferry.yaml')
                red = Redactor(cfg.redact.patterns, cfg.redact.env_vars, cfg.redact.sensitive_paths,
                               environ=env, values=[result['vault_password'], result['certificate'], key.read_text()])
                # Merge streams at the OS pipe, drain continuously, retain at most 1 MiB.
                # Whole-output redaction is intentional: arbitrary multiline patterns/PEM blocks
                # cannot be safely emitted incrementally. On overflow discard ALL captured text,
                # not a raw/truncated prefix which could contain an incomplete secret.
                output = bytearray()
                truncated = threading.Event()
                output_ended = threading.Event()
                launched = True
                try:
                    proc = subprocess.Popen(cmd, cwd=repo, env=env, start_new_session=True,
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                except OSError:
                    launched = False  # no such program, not executable: nothing ran
                    raise
                evidence.start()
                def drain():
                    while True:
                        chunk = proc.stdout.read(8192)
                        if not chunk:
                            output_ended.set()
                            break
                        if not truncated.is_set():
                            if len(output) + len(chunk) > 1024 * 1024:
                                output.clear()
                                truncated.set()
                            else:
                                output.extend(chunk)
                reader = threading.Thread(target=drain, daemon=True)
                reader.start()
                # Lease failure before launch must not leave a live playbook.
                if lease_failed.is_set():
                    terminate()
                while proc.poll() is None:
                    # Renewal transport may stall: stop at the already granted lease deadline,
                    # not only once a failed HTTP request eventually returns.
                    if time.time() >= expires[0]:
                        lease_failed.set()
                        terminate()
                        break
                    try:
                        proc.wait(timeout=0.1)
                    except subprocess.TimeoutExpired:
                        pass
                rc = proc.wait()
                reader.join(timeout=3)
                # Before anything is printed: a closed pipe (`| head`) ends this function, not Ansible's result.
                evidence.stop()
                ended = (rc >= 0 and not killed.is_set() and output_ended.is_set()
                         and not reader.is_alive() and not lease_failed.is_set() and evidence.ended())
                ok = rc == 0 and not lease_failed.is_set()
                if events.exists():
                    summary = parse_file(events, 'FERRY_HOST_BUSY', rc)
                    counts = summary.counts()
                    changed = [name for name, h in summary.hosts.items() if h.state == 'changed']
                if reader.is_alive():
                    print('ferry run: output truncated (descendant kept pipe open)', flush=True)
                elif truncated.is_set():
                    print('ferry run: output truncated (1 MiB limit; captured output withheld)', flush=True)
                else:
                    sys.stdout.write(red.text(output.decode('utf-8', errors='replace')))
                    sys.stdout.flush()
                return rc if rc > 0 else (0 if ok else 1)
            finally:
                terminate()
                if evidence is not None and evidence._thread.ident is not None:
                    evidence.stop()
                if reader is not None:
                    reader.join(timeout=3)
                    if not reader.is_alive() and proc.stdout:
                        proc.stdout.close()
                stop.set()
                if renewer:
                    renewer.join(timeout=25)
                if run_id:
                    try:
                        finish = dict(ok=ok, counts=counts, changed_hosts=changed)
                        if 'run.ended' in contract.info['features']:
                            finish['ended'] = ended or not launched
                        request(f'/api/runs/{run_id}/finish', finish)
                    except Exception:
                        print('ferry run: finish unavailable; service lease will expire', flush=True)
    except KeyboardInterrupt:
        return 130
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
