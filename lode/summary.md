---
owns: ferry, ferry engine, ferry serve, ferry run, ansible plan apply drift, ferry webhook, ferry locks, ferry executor, operator runs, ferry releases
---
# ferry: summary

Atlantis-style plan/apply/drift for Ansible. The engine is independent of any one driver: it runs
from GitLab CI (`ferry plan|apply|drift|unlock`), or as a long-lived webhook service
(`ferry serve`) for a GitHub App or a GitLab project.

## State (0.23.0; per-release detail in CHANGELOG.md)

- S3 service mode uses shared ownership and snapshots, private disposable SQLite
  working copies, immutable audit objects and shared operator switches. Local-state
  mode remains available. Setup and operations: [S3 guide](../docs/s3.md).
- The first start on S3 sets up the empty state (0.21.0), only where nothing of an installation is there; a lost
  state is refused. A refusal or an outage never counts as empty.
  `owned`, written before the first work, makes a state with epoch 0 unacceptable from then on. `ferry s3-init` stays for doing it by hand.
- Cut-off applies keep durable per-inventory blocks with exact-block release codes.
  Takeover ends former queued/running statuses; unknown applies stay failed. Exact
  clean late evidence corrects only unsuperseded statuses; human release needs a new plan.
- Only the two S3 credential sources refresh after authentication failures, using
  one atomic pair and a shared one-minute attempt limit. Other startup secrets are unchanged.

- 0.19.0: every plan and apply has a page of its own from the first comment on, `/runs/job/<id>`, linked by
  comments and commit statuses (#198). A restart keeps posted results, saved deferred hosts and the unlock of a
  closed change (#194, #196, #197); a failed delivery can be redelivered (#195). That release
  added the S3 client (#206); service mode now uses it. [decisions](decisions.md).

- 0.18.2: one fix. The state lock is taken before any database opens, a standby opens none, and audit
  storage uses the DELETE rollback journal instead of WAL (#192). [decisions](decisions.md).

- 0.18.1: fixes only. A plan refused by the static policy takes no lock and no credential (#84); a
  timed-out plan names the limit even with partial host results (#165); the config-digest refusal
  names upgrade defaults too (#81). The digest itself has not changed since 0.16.0.

- 0.18.0: a stop waits for the running job, one owner per state file, matching plan requests share a
  run, GitLab webhooks answer before the access check ends. [decisions](decisions.md) "Stopping".

- 0.17.5: the image includes `hvac` (the `vault` extra) for `community.hashi_vault` lookups; higher
  PyYAML and OpenTelemetry floors.

- 0.17.4: the live "So far" counts ok/skipped as they come.

- 0.17.3: an opened row stays put at the seal even on a page too short to scroll; "earlier applies".

- 0.17.2: run pages never scroll sideways on a phone (the header's sha256 wraps, tables scroll inside).

- 0.17.1: every inventory of a multi-inventory job gets its own "running · Live:" comment (found in the
  ferry-dev proof: the first result replaced the ack before the second inventory started).

- Live run view (0.17.0, #156): the run id is handed out as ansible starts and the "running" comment
  links `/runs/<id>`, which streams the run (SSE `/runs/<id>/events`, Last-Event-ID resume, heartbeat
  15 s, caps `FERRY_LIVE_MAX_PER_RUN`/`_VIEWERS`) from one producer per run through an append-only
  stream log and in-process fan-out, then seals in place into the audit record (hash unchanged in
  meaning). Sealed pages: pinned bar, class board, changes collapsed. Catch-up fixes #158 (expects the
  original run's change set) and #159 (no second job while one runs). [decisions](decisions.md).

- Deferred hosts + catch-up (0.16.0, #154): a guard sets `ferry_defer` {reasons, until} and fails →
  host *deferred* (plan clean, apply skips it); `ferry serve` catches skipped hosts up from the
  default branch after the merge, only while main matches a commit ferry applied; outcomes on the
  run's audit page; `ferry_deferred_hosts_overdue`. Decisions in decisions.md.

- Audit pages (0.15.0, #152): `FERRY_AUDIT_DB` + `FERRY_AUDIT_URL` → every serve plan/apply stored
  insert-only (sha256 + seal + id/hash in the signed marker) and served at `/runs/<ULID>` (header,
  roll-up, full output, raw events/stdout); `/runs?repo=&pr=` trail; forward-auth header access,
  optional own port. [docs/audit.md](../docs/audit.md), [decisions](decisions.md).

- Change-first report (0.14.0, #146/#147): plan/apply comments by change with class coverage,
  Unexpected first (failed, outside expected classes, not from this change, divergent, gaps), cohorts,
  full report published as a GitHub check run / GitLab upload. `report:` in ferry.yaml (classes,
  comment_chars, publish), `ferry-expect:` in the PR body. See [decisions](decisions.md).

- OpenTelemetry job traces (0.12.0, #134/#138): `ferry.job` → phases → `ansible.run` → play → task,
  off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set; trace id in `/jobs` and the comment footer. API stays 5.

- Fewer round trips (0.11.0): `apply.auto_pass_unchanged` (0-change whole-change plan of the head →
  `ferry/apply` success "no changes, nothing to apply (auto)", bare apply skips it),
  `apply.auto_rebase` (GitLab rebase API instead of "N commit(s) behind" refusals; the push re-plans),
  `apply.keep_approval_on_same_diff` (approval survives a rebase with an identical diff). All off by
  default; safety argument in decisions.md "Fewer round trips".

- 0.10.3 (#123): `ferry serve` takes an inventory's lock before credentials only where the plan reaches a
  host; a no-host plan takes none, isn't refused by another change's lock, and gives back its own. See
  [decisions](decisions.md).

- 0.10.2 (#120): a play host pattern with exclusions/intersections (`all:!puppet_era`) is resolved by
  Ansible against each inventory at plan time; an inventory it reaches no host in is out of scope
  (noop plan, no lock, `nothing to apply`). See [decisions](decisions.md).

- 0.10.1 (#117): an apply that ends without applying ends its commit status (refused: failure with
  the reason; not run: canceled), never pending/running; a clean plan that matched no hosts sets apply
  `success: nothing to apply`, and a bare apply skips it. See [decisions](decisions.md).

- Explicit PR plans support `--tags` / `--skip-tags` (0.10.0, #114), preserved in the trusted
  marker and reused by apply; autoplans and drift stay unfiltered. API stays 5. Only 0.10.0+
  appliers read the selection: a 0.9.0 service/CI apply of a tagged plan runs the whole playbook. See
  [task selection](../docs/concepts.md#selecting-tasks-in-a-plan) and [decisions](decisions.md).

- Startup secrets straight from OpenBao KV v2 (0.9.0, #111): `FERRY_*_OPENBAO=<path>#<field>`,
  exclusive with `_FILE`/inline; startup-only except for the two S3 sources. Repository-managed SSH
  host pins (0.9.0, #112): `ssh.known_hosts` in default-branch ferry.yaml; API 5 `run.known_hosts`.
  A 0.9.0 CLI needs an API 5 service for every run; the new schema changes plan digests (re-plan).

- `ferry run --skip-tags` (0.8.0, #109) and checked `ferry run --limit` (0.8.0, #108): the CLI
  validates and resolves the limit against the pinned local inventory before any credentials;
  service API 4 (`run.skip_tags`, `run.limit_checked`). Upgrade the service before the CLI.

- MR plans can be narrowed: `/ferry plan --limit PATTERN` (0.7.0, #102). Ansible resolves the
  pattern in the runner; the marker records `run_limit` and apply uses exactly that. See
  decisions.md and docs/concepts.md#limiting-a-plan.

- `ferry run`: operator Ansible is local; the service verifies OpenBao RS256 identity JWTs,
  authorizes global + default-branch inventory allowlists, owns renewable SQLite leases and
  signing, records the certificate serial. See [operator-runs.md](operator-runs.md).
  Break-glass: no PR approval; an apply must be the default-branch head; short CLI cert TTL;
  every run event audited (jobs + `ferry.runs` log line), optional `--reason`.
- Engine, policy, scope (`--limit` from changed files), per-host results, drift textfile metrics.
- Drivers: explicit `ferry serve` run-only mode (read-only trusted-branch fetch, operator API only),
  GitLab CI (CLI, tag locks) and `ferry serve` (GitHub App or GitLab; SQLite locks in the
  service's state file; per-job OpenBao credentials: workload-identity login, throwaway SSH
  certificate, vault password).
- `ferry executor`: playbooks run as another user/container that can't read the service's secrets.
- Service state file (`FERRY_LOCK_DB`, SQLite) holds locks, seen deliveries (id + body digest, 7 days),
  when each PR head arrived (pins comments to the head they were about), and the job history.
- Intake hardening: stale-event window, replay dedupe, a 1 MiB body cap and socket timeouts. Apply
  gates run before credentials.
- Observability: `/metrics` (Prometheus, fixed label sets), `/jobs` (bounded history, `trace_id`, `cause` from `why.py`), `/healthz`,
  and OpenTelemetry job traces when `OTEL_EXPORTER_OTLP_ENDPOINT` is set (`tracing.py`, #134; see
  decisions.md and docs/operations.md#traces).
- Distribution: wheel on tags (GitLab CI, project PyPI registry); container image
  `ghcr.io/jfryman/ferry` (GitHub Actions, linux/amd64 + linux/arm64). The service and the executor
  are the same image with a different command. See practices.md for the release steps.

## S3 service storage

See [S3 contracts](s3.md) for module seams, ordering, ownership and limits, and the
[operator guide](../docs/s3.md) for setup and recovery.

## Shape

```mermaid
flowchart LR
    CLI["ferry.cli<br/>GitLab CI driver"] --> E["ferry.engine.Engine"]
    SVC["ferry.service, gitlab_service<br/>ferry serve"] --> E
    SVC --> CR["credentials.py<br/>OpenBao per job"]
    SVC --> WS["workspace.py<br/>exact-SHA checkouts"]
    SVC --> ST["state.py<br/>deliveries, heads, jobs"]
    SVC --> M["metrics.py<br/>/metrics"]
    SVC --> TR["tracing.py<br/>OTLP job traces"]
    SVC --> RN["runs.py, run_identity.py<br/>operator run API"]
    E --> VCS["VCSBackend<br/>vcs/github.py, vcs/gitlab.py"]
    E --> L["LockStore<br/>locks.py: SQLite, GitLab tags, memory"]
    E --> R["Runner<br/>runner.py, or executor.py over a socket"]
    R --> CB["callback ferry_events<br/>JSON lines"]
    CB --> RES["results.py<br/>per-host summary"]
    E --> SC["scope.py<br/>files to --limit"]
    E --> P["policy.py"]
    E --> RE["render.py, sanitize.py<br/>comments"]
```

See [decisions.md](decisions.md) for why it's built this way, and [docs/](../docs/concepts.md) for user-facing behavior.

Inventory quarantine and exact-block recovery: [inventory-blocks.md](inventory-blocks.md).
