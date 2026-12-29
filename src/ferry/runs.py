"""Service-owned operator leases. SQLite holds metadata only, never credentials or identity tokens."""
import json
import logging
import re
import sqlite3
import threading
import unicodedata
import uuid
from contextlib import closing
from pathlib import Path

from . import config, limits, sshkeys
from .run_identity import IdentityVerifier, IdentityError
from .run_tags import validate_tags
from .why import Why, cause_of, of_record
from .workspace import Workspace


# Upper bound on a public key line from `ferry run`. Room for post-quantum keys, which run to
# a few kilobytes (ed25519 and ECDSA lines are under 300 characters).
MAX_PUBLIC_KEY_CHARS = 16384


def certificate_details(cert, accepted=None):
    """Read the signed OpenSSH cert's serial and validity (not a configured TTL guess)."""
    details = sshkeys.read_certificate(cert, accepted or sshkeys.parse_key_types(None))
    if details.kind != 1:
        raise ValueError('not a user certificate')
    return str(details.serial), details.valid_before


def duration_seconds(value):
    """'15m', '900s', '1h' or a bare number of seconds -> seconds (positive)."""
    m = re.fullmatch(r'\s*(\d+)\s*([smh]?)\s*', str(value))
    if not m or int(m[1]) <= 0:
        raise ValueError(f'invalid duration {value!r}')
    return int(m[1]) * {'': 1, 's': 1, 'm': 60, 'h': 3600}[m[2]]
log = logging.getLogger("ferry.runs")


def clean_text(value, limit, spaces=False):
    """Strip control/format characters and collapse whitespace: safe in a log line or comment.
    With spaces, whitespace controls (newline, tab) become spaces first (free text: reasons)."""
    if spaces:
        value = ''.join(' ' if c.isspace() else c for c in value)
    value = ''.join(c for c in value if not unicodedata.category(c).startswith('C'))
    return ' '.join(value.split())[:limit]


def audit_line(event, run, **extra):
    """One greppable audit log line per CLI run event: who, what inventory, what SHA, when."""
    fields = dict(run=run.get('run_id'), subject=run.get('subject'), name=run.get('display_name'),
                  inventory=run.get('inventory'), sha=run.get('sha'), mode=run.get('mode'),
                  limit=run.get('limit'), limit_hosts=run.get('limit_hosts'), tags=run.get('tags'), skip_tags=run.get('skip_tags'), playbook=run.get('playbook'), reason=run.get('reason'), **extra)
    log.info("cli run %s: %s", event, ' '.join(f'{k}={json.dumps(v)}' for k, v in fields.items() if v is not None))


CLI_OFF = Why('switched_off', 'CLI runs disabled while applies are disabled: check/apply is client-chosen')


class RunError(ValueError):
    # The job record's `cause` where `text` doesn't name one itself (why.Why).
    CAUSES = {400: 'bad_request', 403: 'not_allowed', 413: 'bad_request'}

    def __init__(self, status, text):
        self.status, self.text = status, text
        self.cause = text.cause if isinstance(text, Why) else self.CAUSES.get(status, 'other')


class Runs:
    def __init__(self, service, verifier=None):
        self.svc = service
        s = service.settings
        self.verifier = verifier or IdentityVerifier(s.run_oidc_issuer, s.run_oidc_audience, clock=service.clock)
        self.mutex = threading.RLock()
        self.config_mutex = threading.Lock()
        self.inflight = set()  # signing owns its lock until the bounded upstream calls return
        # API intentionally requires persistent service locks, not a second lock store.
        self.path = service.locks.path
        if not getattr(service.state, "deferred", False):
            self.initialize()

    def initialize(self):
        with closing(self.db()) as db:
            db.execute('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, data TEXT NOT NULL)')

    def _start_ready(self, run, *, returning=False):
        """Before signing, and once more before the credentials leave (`returning`). S3 mode reads the switches,
        and that can take long: whatever else could forbid the start is asked after it, here."""
        def still():
            off = self.svc.halted()
            if off:
                raise RunError(503, Why('not_started', f"{off}; nothing started"))
            if self.svc.clock() >= run['lease_expires_at']:
                raise RunError(503, Why('lease_expired', 'initial lease expired'))
        still()
        persistence = getattr(self.svc.state, "persistence", None)
        if not persistence:
            return
        from .runner import RunNotStarted, RunRequest
        try:
            if returning:  # reads the switches in each of its rounds
                persistence.start(RunRequest("", "", check=False), {"receipt": persistence.receipt},
                                  refusal=lambda: (self.svc._disabled('apply', fresh=True) or self.svc.halted()))
            else:
                off = self.svc._disabled('apply', fresh=True)
                if off:
                    raise RunError(503, off)
                persistence.require_ready()
        except RunNotStarted as error:
            raise RunError(503, Why(cause_of(error), str(error))) from None
        still()

    def db(self):
        if getattr(self.svc.state, "deferred", False) and self.svc.state._claim is None:
            raise RuntimeError("run database requires ownership")
        persistence = getattr(self.svc.state, "persistence", None)
        if persistence:
            return persistence.operator_connection()
        return sqlite3.connect(self.path, timeout=30, isolation_level=None)

    def save(self, run):
        with closing(self.db()) as db:
            db.execute('INSERT OR REPLACE INTO runs VALUES (?, ?)', (run['run_id'], json.dumps(run)))

    def expire(self):
        with self.mutex, closing(self.db()) as db:
            for (data,) in db.execute('SELECT data FROM runs').fetchall():
                run = json.loads(data)
                if run['run_id'] not in self.inflight and run['lease_expires_at'] <= self.svc.clock():
                    self.complete(run, 'error')

    def _never_started(self, rid, inventory, holder):
        """Its operator got an error and no credentials: take back the run and its lock, whatever can be saved."""
        with self.mutex:
            try:
                with closing(self.db()) as db:
                    db.execute('BEGIN IMMEDIATE')
                    db.execute('DELETE FROM locks WHERE key = ? AND holder = ?', (inventory, holder))
                    db.execute('DELETE FROM runs WHERE id = ?', (rid,))
                    db.execute('COMMIT')
            finally:  # S3 mode: gone from the working copy, so if this save fails too, the next one says so
                self.inflight.discard(rid)

    def complete(self, run, result):
        # Record before releasing the lock; a failed audit write fails closed.
        now = self.svc.clock()
        from .inventory_blocks import finished_block_reason
        reason = finished_block_reason(ended=run.get('ended', result == 'ok'))
        if reason and run['mode'] == 'apply' and run.get('state', 'active') == 'active':
            # The remote CLI enforces its lease, not the service job timeout. Discard
            # legacy job_deadline values too: elapsed configuration is not evidence.
            self.svc.inventory_blocks.put(
                dict(run_id=run['run_id'], inventory=run['inventory'], sha=run['sha'],
                     hosts=run.get('limit_hosts') or [], job=None, pr=None, started=run['started'],
                     deadline=None, certificate_expires_at=run.get('certificate_expires_at')),
                'ferry ended while it ran' if result == 'error' else reason)
        self.svc.state.record_job({**run, 'action': 'apply' if run['mode'] == 'apply' else 'plan',
            'trigger': 'cli', 'user': run['subject'], 'result': result,
            'cause': None if result == 'ok' else 'lease_expired' if result == 'error' else of_record(run),
            'seconds': max(0, now-run['started'])})
        audit_line(result if result != 'error' else 'expired', run, seconds=round(max(0, now-run['started']), 1),
                   counts=run.get('counts'))
        self.svc.metrics.job_done('apply' if run['mode'] == 'apply' else 'plan', result,
                                 max(0, now-run['started']), now, trigger='cli')
        self.svc.locks.release(run['inventory'], run['holder'])
        with closing(self.db()) as db:
            db.execute('DELETE FROM runs WHERE id = ?', (run['run_id'],))

    def request(self, path, headers, body):
        claims = None
        try:
            persistence = getattr(self.svc.state, 'persistence', None)
            if self.svc.standby or (persistence and not persistence.accepting()):
                raise RunError(503, Why('not_started', "another ferry owns the state file, try again later"))
            if len(body) > self.svc.settings.max_body_bytes:
                raise RunError(413, 'body too large')
            auth = headers.get('Authorization', '')
            if not auth.startswith('Bearer '):
                raise RunError(401, 'identity required')
            claims = self.verifier.verify(auth[7:])
            subjects = self.svc.settings.run_allowed_subjects
            groups = self.svc.settings.run_allowed_groups
            # Empty entries never match: unset env lists split to ('',), and a groups claim may hold "".
            subjects = {x for x in subjects if x}
            groups = {x for x in groups if x}
            if claims['sub'] not in subjects and not {g for g in claims.get('groups', []) if g} & groups:
                raise RunError(403, 'subject not allowed')
            try:
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError()
            except ValueError:
                raise RunError(400, 'bad json')
            fields = {
                '/api/runs/release': {'inventory', 'code', 'reason', 'unverified'},
                '/api/runs': {'inventory', 'limit', 'mode', 'sha', 'reason', 'playbook', 'public_key', 'tags', 'skip_tags', 'limit_hosts', 'limit_inventory_path'},
            }
            route = re.fullmatch(r'/api/runs/([a-f0-9]{32})/(lease|finish)', path)
            allowed = fields.get(path)
            if route:
                allowed = set() if route[2] == 'lease' else {'ok', 'ended', 'counts', 'changed_hosts'}
            if allowed is None:
                raise RunError(404, 'unknown run')
            unknown = data.keys() - allowed
            if unknown and path in ('/api/runs', '/api/runs/release'):
                raise RunError(400, 'unknown field: ' + sorted(unknown)[0])
            if path == '/api/runs/release':
                return self.release(claims, data)
            self.svc.recover_drift()
            self.expire()
            if path == '/api/runs':
                if self.svc.standby or (persistence and not persistence.accepting()):
                    raise RunError(503, Why('not_started', "another ferry owns the state file, try again later"))
                if self.svc.stopping.is_set():  # leases and results of runs under way still count
                    raise RunError(503, Why('not_started', 'ferry is stopping, try again later'))
                return 201, self.start(claims, data)
            with self.mutex:
                m = re.fullmatch(r'/api/runs/([a-f0-9]{32})/(lease|finish)', path)
                if not m:
                    raise RunError(404, 'unknown run')
                with closing(self.db()) as db:
                    row = db.execute('SELECT data FROM runs WHERE id = ?', (m[1],)).fetchone()
                if not row:
                    raise RunError(404, 'unknown run')
                run = json.loads(row[0])
                if run['subject'] != claims['sub']:
                    raise RunError(403, 'different subject')
                if run.get('state', 'active') != 'active':
                    raise RunError(409, 'run pending')
                if unknown:
                    raise RunError(400, 'unknown field: ' + sorted(unknown)[0])
                if m[2] == 'lease':
                    run['lease_expires_at'] = min(self.svc.clock() + self.svc.settings.run_lease_seconds,
                                                  run['certificate_expires_at'])
                    self.save(run)
                    return 200, {'lease_expires_at': run['lease_expires_at']}
                if not isinstance(data.get('ok'), bool):
                    raise RunError(400, 'ok must be boolean')
                # Client-supplied results are assertions, not evidence. Keep bounded numeric totals
                # only; no task output, arbitrary field names or free-text messages in the audit.
                counts = data.get('counts', {})
                if not isinstance(counts, dict) or any(k not in ('hosts', 'changed_tasks', 'failed_tasks') or
                        not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 10**9
                        for k, v in counts.items()):
                    raise RunError(400, 'invalid counts')
                if 'ended' in data and type(data['ended']) is not bool:
                    raise RunError(400, 'ended must be boolean')
                run['ended'] = data.get('ended', data['ok'])
                run['counts'] = counts
                self.complete(run, 'ok' if data['ok'] else 'failed')
                return 200, {'ok': True}
        except IdentityError:
            log.warning("cli run refused: invalid identity token (%s)", path if path == '/api/runs' else 'lease/finish')
            return 401, {'error': 'invalid identity token'}
        except RunError as e:
            if claims is not None:
                self.refused(path, claims, body, e)
            else:
                log.warning("cli run refused: %s (%s)", e.text, e.status)
            return e.status, {'error': e.text}
        except Exception as e:
            log.warning("run unavailable (%s)", type(e).__name__)
            # Never echo upstream errors or bodies containing credentials.
            return 503, {'error': 'run unavailable'}

    def refused(self, path, claims, body, err):
        """A refusal for a verified identity: an audit log line, and a job record for starts."""
        try:
            data = json.loads(body)
            data = data if isinstance(data, dict) else {}
        except ValueError:
            data = {}
        sha = data.get('sha') if re.fullmatch('[a-f0-9]{40}', str(data.get('sha', ''))) else None
        inv = data.get('inventory') if isinstance(data.get('inventory'), str) else None
        inv = clean_text(inv, 128) or None if inv else None
        mode = data.get('mode') if data.get('mode') in ('check', 'apply') else None
        name = claims.get(self.svc.settings.run_name_claim)
        run = dict(subject=claims['sub'], display_name=clean_text(name, 128) if isinstance(name, str) else None,
                   inventory=inv, sha=sha, mode=mode)
        limit_invalid = limits.problem(data.get('limit')) is not None
        if not limit_invalid:
            run['limit'] = data.get('limit')
        tags_invalid = False
        try:
            run['tags'] = validate_tags(data.get('tags'))
        except ValueError:
            tags_invalid = True
        skip_tags_invalid = False
        try:
            run['skip_tags'] = validate_tags(data.get('skip_tags'))
        except ValueError:
            skip_tags_invalid = True
        audit_line('refused', run, status=err.status, error=err.text,
                   **({'limit_invalid': True} if limit_invalid else {}),
                   **({'skip_tags_invalid': True} if skip_tags_invalid else {}),
                   **({'tags_invalid': True} if tags_invalid else {}))
        if path != '/api/runs':
            return
        try:
            self.svc.state.record_job({**run, 'action': 'apply' if mode == 'apply' else 'plan', 'trigger': 'cli',
                'user': claims['sub'], 'result': 'refused', 'cause': err.cause, 'started': self.svc.clock(), 'seconds': 0})
        except Exception:
            log.exception("couldn't record a refused cli run")

    def release(self, claims, data):
        svc = self.svc
        if svc.settings.mode != 'run-only':
            raise RunError(404, 'release requires a comment in webhook mode')
        if not isinstance(data.get('inventory'), str) or not data['inventory']:
            raise RunError(400, 'inventory is required')
        reason = data.get('reason')
        if not isinstance(reason, str) or len(reason) > 1024:
            raise RunError(400, 'a reason is required (max 1024 chars)')
        reason = clean_text(reason, 1024, spaces=True)
        if not reason:
            raise RunError(400, 'a reason is required')
        unverified = data.get('unverified', False)
        if type(unverified) is not bool:
            raise RunError(400, 'unverified must be boolean')
        # Exactly the default-branch identity/inventory boundary used for operator applies;
        # release neither checks out a client revision nor requests an execution credential.
        ws = Workspace(svc.workspace.root / 'operator-config', svc.workspace.remote,
                       svc.workspace._token, git_user=svc.workspace.git_user,
                       git_timeout=svc.workspace.git_timeout)
        with self.config_mutex:
            main, _ = ws.main(svc.settings.default_branch)
            if not (main / 'ferry.yaml').is_file():
                raise RunError(503, Why('config_invalid', 'trusted config unavailable'))
            cfg = config.load(main / 'ferry.yaml')
        try:
            inv = cfg.inventory(data.get('inventory'))
        except KeyError:
            raise RunError(400, 'unknown inventory')
        identities = {claims['sub'], *(g for g in claims.get('groups', []) if g)}
        if not identities.intersection(cfg.apply_for(inv.name).run_allowed):
            raise RunError(403, 'inventory not allowed')
        with self.mutex, svc.inventory_blocks.mutex:
            self.expire()
            svc.inventory_blocks.recover()
            rows, why = svc.inventory_blocks.select_release(inv.name, data.get('code'))
            if why is None:
                why = svc.inventory_blocks.release_refusal(rows, unverified=unverified)
            if why:
                raise RunError(409, why)
            released = [svc.inventory_blocks.release(row, claims['sub'], reason, verified=not unverified)
                        for row in rows]
        return 200, {'ok': True, 'evidence': svc.inventory_blocks.release_evidence(released[0])}

    def start(self, claims, data):
        svc, now = self.svc, self.svc.clock()
        if data.get('mode') not in ('check', 'apply') or not re.fullmatch('[a-f0-9]{40}', str(data.get('sha', ''))):
            raise RunError(400, 'invalid mode or sha')
        playbook = data.get('playbook')
        if not isinstance(playbook, str) or not 0 < len(playbook) <= 512 or playbook.startswith('/') or '\\' in playbook or any(p in ('', '.', '..') for p in playbook.split('/')) or any(ord(c) < 32 or ord(c) == 127 for c in playbook):
            raise RunError(400, 'invalid repo-relative playbook')
        reason = data.get('reason')
        if reason is not None and (not isinstance(reason, str) or len(reason) > 1024):
            raise RunError(400, 'invalid reason')
        reason = clean_text(reason, 256, spaces=True) or None if reason else None
        limit = data.get('limit')
        if limits.problem(limit):
            raise RunError(400, 'invalid limit')
        limit_hosts = data.get('limit_hosts')
        if limit_hosts is not None:
            try:
                limits.validate_hosts(limit_hosts)
            except ValueError:
                raise RunError(400, 'invalid resolved limit hosts')
            if limit is None:
                raise RunError(400, 'resolved hosts require limit')
        if limit_hosts is None and data.get('limit_inventory_path') is not None:
            raise RunError(400, 'limit inventory requires resolved hosts')
        try:
            tags = validate_tags(data.get('tags'))
        except ValueError:
            raise RunError(400, 'invalid tags')
        try:
            skip_tags = validate_tags(data.get('skip_tags'))
        except ValueError:
            raise RunError(400, 'invalid skip_tags')
        # Validate before locking or calling OpenBao: only a throwaway key of a type the CA signs
        # (FERRY_OPENBAO_SSH_KEY_TYPES). The error names only registered types, never client text.
        pub = data['public_key']
        if not isinstance(pub, str) or len(pub) > MAX_PUBLIC_KEY_CHARS:
            raise RunError(400, 'invalid public key')
        # No OpenBao means no signing at all (503 below); check the key against the default meanwhile.
        accepted = svc.bao.s.ssh_key_types if svc.bao is not None else sshkeys.parse_key_types(None)
        try:
            sshkeys.read_public_key(pub, accepted)
        except ValueError as error:
            raise RunError(400, f'invalid public key: {error}')
        off = svc._disabled('apply')
        if off:
            raise RunError(403, CLI_OFF)
        if svc.bao is None:
            raise RunError(503, Why('credentials_failed', 'credentials not configured'))
        # Separate main checkout from the webhook worker: it may be reading its own main directory.
        ws = Workspace(svc.workspace.root / 'operator-config', svc.workspace.remote,
                       svc.workspace._token, git_user=svc.workspace.git_user,
                       git_timeout=svc.workspace.git_timeout)
        # Slow config fetches serialize only other starts, never existing lease renewals.
        with self.config_mutex:
            main, head = ws.main(svc.settings.default_branch)
            if svc.settings.mode == 'run-only' and not (main / 'ferry.yaml').is_file():
                raise RunError(503, Why('config_invalid', 'trusted config unavailable'))
            cfg = config.load(main / 'ferry.yaml')
            from .ssh import known_hosts
            try:
                _, host_keys = known_hosts(cfg, main)
            except ValueError as error:
                raise RunError(503, Why('config_invalid', str(error))) from None
        # An apply runs only the reviewed default-branch head (the CLI analogue of refusing a stale
        # PR plan). Check mode may name any published SHA. The SHA is still a client assertion.
        if data['mode'] == 'apply' and data['sha'] != head:
            raise RunError(409, Why('head_moved', f"apply requires the {svc.settings.default_branch} head ({head[:12]}): "
                                                  "merge and pull, then retry"))
        try:
            inv = cfg.inventory(data.get('inventory'))
        except KeyError:
            raise RunError(400, 'unknown inventory')
        if limit_hosts is not None and data.get('limit_inventory_path') != inv.path:
            raise RunError(409, Why('bad_request', 'checked limit inventory does not match trusted config'))
        allowed = cfg.apply_for(inv.name).run_allowed
        identities = {claims['sub'], *(g for g in claims.get('groups', []) if g)}
        if not identities.intersection(allowed):
            raise RunError(403, 'inventory not allowed')
        blocked = svc.inventory_blocks.refusal(inv.name) if data['mode'] == 'apply' else None
        if blocked:
            raise RunError(409, blocked)
        if svc._disabled('apply'):
            raise RunError(403, CLI_OFF)
        now = svc.clock()
        rid = uuid.uuid4().hex
        name = claims.get(svc.settings.run_name_claim)
        if not isinstance(name, str):
            name = claims['sub']
        name = clean_text(name, 128) or claims['sub']
        holder = f"run:{rid} ({name}; sub={claims['sub']})"
        run = dict(run_id=rid, holder=holder, subject=claims['sub'], display_name=name, inventory=inv.name,
                   limit=limit, limit_hosts=limit_hosts, limit_host_count=len(limit_hosts) if limit_hosts else None, tags=tags, skip_tags=skip_tags, mode=data['mode'], sha=data['sha'], playbook=playbook, reason=reason, state='pending', started=now,
                   certificate_serial=None, certificate_expires_at=now + svc.settings.run_lease_seconds,
                   lease_expires_at=now + svc.settings.run_lease_seconds)
        token = None
        try:
            # Same table/transaction as PR locks. Persist the initial lease atomically with acquire:
            # a service crash between separate inserts must not leave an immortal operator holder.
            with self.mutex, closing(self.db()) as db:
                # Expiry can release the old lock after the earlier guard. Recheck while holding the
                # same mutex as expiry, so a newly quarantined inventory never reaches signing.
                blocked = svc.inventory_blocks.refusal(inv.name) if data['mode'] == 'apply' else None
                if blocked:
                    raise RunError(409, blocked)
                db.execute('BEGIN IMMEDIATE')
                try:
                    held = db.execute('SELECT holder FROM locks WHERE key = ?', (inv.name,)).fetchone()
                    if held:
                        raise RunError(409, Why('inventory_locked', 'inventory locked'))
                    db.execute('INSERT INTO locks (key, holder, sha, user, since) VALUES (?, ?, ?, ?, ?)',
                               (inv.name, holder, data['sha'], claims['sub'], now))
                    db.execute('INSERT INTO runs VALUES (?, ?)', (rid, json.dumps(run)))
                    db.execute('COMMIT')
                    self.inflight.add(rid)
                except BaseException:
                    db.execute('ROLLBACK')
                    raise
            token = svc.bao.login()
            if svc._disabled('apply'):
                raise RunError(403, CLI_OFF)
            # CLI certificates leave the service: ask for a short TTL (#53), and refuse one that
            # came back longer than asked (a role default or misconfiguration), 60 s for skew.
            ttl = svc.settings.run_cert_ttl
            # CLI certificates are used from operator machines, not from where the service runs:
            # sign with the CLI role (#69) when one is configured, so its source networks, TTL and
            # principal are set in OpenBao separately from the service's role.
            self._start_ready(run)
            cert = svc.bao.sign_ssh_key(token, pub, ttl=ttl, role=svc.settings.run_ssh_role,
                                        principal=svc.settings.run_ssh_principal)
            serial, expires = certificate_details(cert, svc.bao.s.ssh_key_types)
            if expires <= svc.clock():
                raise ValueError('certificate expired')
            if expires > svc.clock() + duration_seconds(ttl) + 60:
                raise ValueError('certificate longer than run_cert_ttl')
            password = svc.bao.read_field(token, svc.bao.s.vault_password_path, svc.bao.s.vault_password_field) \
                       if svc.bao.s.vault_password_path else ''
            svc.bao.revoke(token)
            token = None
            with self.mutex:
                # Expiry skips in-flight signing so no certificate is minted after releasing its
                # lock. A slow start still fails, rather than resurrecting an elapsed initial lease.
                blocked = svc.inventory_blocks.refusal(inv.name) if data['mode'] == 'apply' else None
                if blocked:
                    raise RunError(409, blocked)
                if svc.clock() >= run['lease_expires_at'] or svc.clock() >= expires:
                    raise RunError(503, Why('lease_expired', 'initial lease expired'))
                with closing(self.db()) as db:
                    persisted = db.execute('SELECT data FROM runs WHERE id = ?', (rid,)).fetchone()
                    held = db.execute('SELECT holder FROM locks WHERE key = ?', (inv.name,)).fetchone()
                if not persisted or json.loads(persisted[0]).get('state') != 'pending' or not held or held[0] != holder:
                    raise RunError(409, Why('inventory_locked', 'run or lock lost during start'))
                if svc._disabled('apply'):
                    raise RunError(403, CLI_OFF)
                run.update(state='active', certificate_serial=serial, certificate_expires_at=expires,
                           lease_expires_at=min(svc.clock() + svc.settings.run_lease_seconds, expires))
                self.save(run)
                # Fail closed if the issuance audit cannot be persisted. No credentials in this row.
                svc.state.record_job({**run, 'action': 'apply' if run['mode'] == 'apply' else 'plan',
                    'trigger': 'cli', 'user': run['subject'], 'result': 'issued', 'seconds': 0})
                audit_line('issued', run, serial=serial, certificate_expires_at=int(expires))
                self.inflight.discard(rid)
            self._start_ready(run, returning=True)
            return dict(run_id=rid, limit_hosts=limit_hosts, tags=run['tags'], skip_tags=run['skip_tags'], certificate=cert, vault_password=password,
                        lease_expires_at=run['lease_expires_at'], inventory_path=inv.path,
                        ssh_user=svc.settings.ssh_user, known_hosts=host_keys)
        except BaseException:
            self._never_started(rid, inv.name, holder)
            raise
        finally:
            if token:
                svc.bao.revoke(token)
