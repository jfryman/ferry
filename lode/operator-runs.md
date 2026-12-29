# Operator runs

[Up: summary](summary.md) · [Decisions](decisions.md) · [User contract](../docs/run.md)

- Service is the junction: only it signs, after identity, inventory authorization, switches and
  the shared SQLite inventory lock. OpenBao stores identity/tokens, never locks or job state.
- API is disabled without issuer + audience. Fixed RS256 verification uses issuer JWKS; no
  token-selected URL or algorithm. Allowlisted entity subject or signed groups plus explicit
  `apply.run_allowed` (both modes, inventory override) are required. Default deny. Use `sub:` and `group:` to match only the named claim type;
  legacy bare inventory entries match both and warn. Env prefixes must agree with the variable.
- Short-term login is the lab's admin-created entity + token alias + constrained token role.
  Operator token policy mints identity JWTs only. Google OIDC is future login work, not a service
  dependency. OpenBao identity-token endpoint is GET (`bao read`, not `write`).
- Slow configuration/signing calls do not hold the active-lease mutex; renewals on other
  inventories remain available. In-flight signing retains its lock until bounded upstream
  calls return; a timed-out initial lease cannot be resurrected or return credentials.
- SQLite `runs` stores nonsecret lease metadata. Reaper expires persisted runs after restart.
  PR IDs remain integers; operator holders are `run:<id> (<subject>)`, never looked up as PRs.
- Signed certificate expiry is the hard lease cap; key ID is untouched, role-controlled.
  `/jobs` correlates sshd serial with subject, run ID, full SHA, inventory, limit and mode.
- Lease/finish require the same verified subject. A run ID isn't authorization. Credentials are
  returned once to the starting caller, never retained in SQLite.
- Operator CLI refuses dirty/unpublished code, generates a private temporary key of the type the service advertises (`ssh_key_types`; ed25519 for older services), renews
  leases, kills Ansible on lease failure and finishes/wipes in finally and SIGINT/SIGTERM.
- A local playbook can read everything its OS user can. Minimal env/temp HOME are not a sandbox.
  Dedicated operator containers/accounts are the recommended boundary; no inherited API tokens.
- Lease expiry/finish cannot revoke SSH certificates or established sessions. It frees the lock,
  not access. Short TTL + narrow principal are mandatory operational mitigations.
- Operator claims about SHA/mode/results are not execution attestation. An authorized identity
  is trusted to exercise its inventory credentials. Check mode is not a security sandbox.

[Local lab](../deploy/local/README.md): `run`, `run-apply`, `run-denied`, `run-contention`, `run-expiry`.

## Operator identity and routing
- Apply disable gates every new CLI run: check/apply is client-chosen and the certificate
  cannot enforce check mode. Existing credentials are not revoked by a switch.
- Authorization/ownership use `sub`. `FERRY_RUN_NAME_CLAIM` (default `name`) supplies a
  sanitized 128-character display name for lock holders and audit, never metric labels.
- `iat`/`nbf` permit 30 seconds skew; `exp` remains strict.
- One backend listener: ingress must expose only authenticated POST operator API routes,
  plus explicitly enabled code-host webhook routes. `/jobs` and `/metrics` stay private.

## Pending start and audit contract
- Starts persist `pending`; lease/finish refuse pending runs (409). After signing, the service
  verifies pending state and matching lock under the mutex before activation/credential return.
- Issuance appends an `issued` audit row before returning credentials; finish/expiry appends
  its own row. Metrics count completion only. Playbook is bounded repo-relative, client asserted.
- Scheduled drift acquires each inventory lock before credentials, records/skips held inventories,
  and releases its `drift` holder in finally. PR/operator paths refuse that string holder.
- CLI terminal streams are merged/drained and buffered up to 1 MiB then redacted (vault password/cert/private key,
  config patterns and built-ins, even short explicit secrets). On overflow withhold all text and
  report truncation. Whole-output processing safely covers arbitrary cross-line patterns; use
  no_log/diff:false for sensitive tasks regardless.

## Drift restart recovery
- Once per service lifetime, a serial-executor idle barrier acknowledges only after the previous
  job and cleanup finish. Only then release stale `drift` holders. Retry busy/unavailable probes;
  do not begin new scheduled drift before this succeeds. Never reap a new active drift.
- Without a sidecar, fail closed; a restarted service cannot prove old local Ansible is gone.
  Manual verified process shutdown precedes stale local lock removal. One service owns SQLite.
- Recheck apply switches immediately before signing and immediately before run activation/return.

## Operator tags are intent, not authorization
`ferry run --tags` accepts a bounded ASCII comma-separated list, passed as one argv value with no
shell. CLI and API share validation; order and duplicates are preserved in persisted runs, jobs
and audit logs. No normalization that could change intent. Tags do not constrain certificates;
service-side tag policy is future work, not an authorization gate in this change.

## Run-only service
`FERRY_MODE=run-only` builds the same Service/Runs with no VCS client or webhook secret.
HTTPS repository URL + re-read token file (Contents: read) and explicit default branch reuse
Workspace's secret-free git argv and fresh trusted config/head fetch on every start. Startup
also fetches and validates ferry.yaml. This avoids a second local config source or stale head
snapshot. Webhook route, ack recovery, worker and drift scheduler are not started. Existing
drift locks are not reaped without proof; migrations must stop old execution first. Identity,
allowlists, switches, locks and signing remain on the existing Runs path, tested in both modes.


## Operator skip tags
`--skip-tags` mirrors tag selection with shared validation, preserved order/duplicates, one argv
value and exact audit fields (`skip_tags`, or `skip_tags_invalid` without raw refused input).
API 3 feature `run.skip_tags` plus a 201 echo gates execution. `/jobs` includes the asserted list;
no certificate policy is implied. Both flags can be combined. See [API](../docs/api.md).

## Checked limits
`--limit` shares plan character validation and the shipped resolver; the CLI runs resolution
against its pinned local inventory before key generation/identity/signing. API 4 feature
`run.limit_checked` gates the flag and echoes client-asserted hosts. Private logs retain the list;
`/jobs` adds only `limit_host_count`. No host match means no run starts. Inventory plugins execute
locally without run credentials; the submitted inventory path must match trusted config before signing. See [API](../docs/api.md).

## Trusted SSH host pins

API 5 `run.known_hosts`: service validates default-branch `ssh.known_hosts` before signing,
returns exact contents (null if unset), and the CLI creates a temporary local file for strict
SSH checks. New CLIs require the feature for every run. Old CLIs ignore pins: upgrade both
sides; service first. Configured pins and `--no-host-key-checking` conflict before local
Ansible execution, though the service may already have issued the certificate.
See [decision](decisions.md#ssh-host-pins-belong-to-trusted-repository-configuration) and
[API contract](../docs/api.md).
