# Operations

Runbooks for running `ferry serve`.

- [Health check](#health-check)
- [Freeze applies](#freeze-applies)
- [Stop automatic plans](#stop-automatic-plans)
- [Release a stuck lock](#release-a-stuck-lock)
- [A drift lock survives a restart](#a-drift-lock-survives-a-restart)
- [Back up the state file](#back-up-the-state-file)
- [Rotate secrets](#rotate-secrets)
- [Metrics](#metrics)
- [Alerts](#alerts)
- [Job history](#job-history)
- [Upgrade](#upgrade)

The examples use `kubectl`. Use the equivalent `docker exec` or `nomad alloc exec` elsewhere. The
`curl` examples assume you are inside the private network, on the service's port.

For S3 installations, use the [S3 operations guide](s3.md) for setup, shared
freezes, key rotation, storage outages, takeover and trusted-state recovery.

## Health check

```bash
curl -s http://ferry:8080/healthz
```

```json
{"ok": true, "queued": 0, "last_job": {"job": "plan", "pr": 12, "ok": true, "seconds": 41.2},
 "switches": {"plan": true, "apply": true, "autoplan": true}}
```

`queued` is the number of jobs waiting. Jobs run one at a time, so a long apply delays everything
behind it.

## Freeze applies

For an incident, a change freeze, or a suspected compromise of a writer's account. The service
keeps running: locks are still released on close, and drift still runs.

```bash
kubectl -n ferry exec deploy/ferry -c ferry -- ferry switch apply off --reason "change freeze until Monday"
kubectl -n ferry exec deploy/ferry -c ferry -- ferry switch            # show the switches
kubectl -n ferry exec deploy/ferry -c ferry -- ferry switch apply on
```

- Refuses applies already waiting in the queue. In S3 mode each apply checks the
  shared switch freshly; automatic plans also use the polled value.
- A refused `/ferry apply` gets a note on the change that includes the reason.
- It also refuses all new [`ferry run`](run.md) runs, check mode included.
- It does not revoke credentials already issued, and does not stop a job that is running.

In local-state mode, `ferry switch` writes or removes a file named `disable-apply` in `FERRY_SWITCH_DIR` (default: the
directory of `FERRY_LOCK_DB`). Run it where that volume is mounted. The service reads the file on
every request and before each queued job. If the service cannot check the directory, applies and
automatic plans count as disabled.

In S3 mode the command writes a [shared switch](s3.md#freeze-work-across-all-copies),
so the freeze survives takeover. Local off files still apply. A failed or
unconfirmed switch write is not a confirmed freeze.

For a permanent plan-only ferry, set `FERRY_ALLOW_COMMANDS=plan` and restart.

None of this is in `ferry.yaml`, so a merge cannot flip it.

## Stop automatic plans

```bash
kubectl -n ferry exec deploy/ferry -c ferry -- ferry switch autoplan off --reason "investigating"
```

Pushes no longer plan, and automatic plans waiting in the queue are dropped. `/ferry plan` still
works. The permanent form is `FERRY_DISABLE_AUTOPLAN=1`.

| Switch | How | Effect |
|---|---|---|
| `disable-apply` file or shared S3 apply switch | `ferry switch apply off` | Applies and CLI runs refused at once |
| `disable-autoplan` file or shared S3 autoplan switch | `ferry switch autoplan off` | No plans on push |
| `FERRY_ALLOW_COMMANDS=plan` | Environment, restart | Plan-only ferry |
| `FERRY_DISABLE_AUTOPLAN=1` | Environment, restart | Plans only on `/ferry plan` |

## Release a stuck lock

First find out who holds it. The refusal comment on the blocked change names the holder.

| Holder | What to do |
|---|---|
| An open change | Merge or close it, or comment `/ferry unlock` on **that** change (needs write access). Its plan stops counting. |
| A closed or merged change | Usually nothing. ferry frees the lock, also after a restart once the executor is idle, and the next plan takes a stale one over. If the code host was unreachable when ferry checked, retry. Without an executor, a restart can leave the lock (the log says "is closed, but keeps its lock"): make sure that no `ansible-playbook` of it still runs, then comment `/ferry unlock` on that change. |
| An operator run (`run:<id>`) | It is released when the run finishes or its lease expires (`FERRY_RUN_LEASE_SECONDS`, 5 minutes by default, after the last renewal). `GET /jobs` shows who started it. |
| A scheduled job (`drift`) | A drift run in progress. It is released when the run ends. See the next section if it is not. |

Do not edit the state file while the service is running, except as the last resort described
below.

## A drift lock survives a restart

For S3 mode, follow [S3 crash and takeover recovery](s3.md#after-a-crash-or-takeover);
do not edit a process's private working database. The manual SQL steps below are
for local-state mode only.

If the service is restarted during a drift run, the `drift` holder stays in the lock table.

- **With an executor:** the service recovers by itself. Once the executor confirms it is idle (the
  previous job and its cleanup have finished), the service releases stale `drift` holders. This
  happens once per service lifetime, and no new scheduled drift starts before it.
- **Without an executor:** the service cannot prove that the old Ansible process is gone, so it
  keeps the lock. Recover by hand:

  1. Stop the service.
  2. Verify that no `ansible-playbook` process from the old instance is still running.
  3. Remove the row, with the state volume mounted, and start the service:

     ```bash
     python -c 'import sqlite3; db = sqlite3.connect("/var/lib/ferry/state/locks.db"); db.execute("DELETE FROM locks WHERE holder = ?", ("drift",)); db.commit()'
     ```

## Back up the state file

This section applies to local-state mode. Do not back up or restore an S3
process's private SQLite working copy as authoritative state. See
[S3 trusted-state recovery](s3.md#recover-an-unsafe-state-bucket).

`FERRY_LOCK_DB` is one SQLite file. It holds:

- the locks,
- seen webhook deliveries (7 days),
- when each change head arrived,
- the job history,
- operator run leases.

It holds no tokens or passwords.

**Losing it frees every lock.** A second change could then plan while the first is mid-flight.
After a loss on GitHub, ferry also no longer knows when existing heads arrived, so comment
commands on existing pull requests are refused until a new push arrives or the commenter uses
`--sha`.

Back it up with the volume. Run one service per file.

`FERRY_AUDIT_DB` ([audit pages](audit.md)) is a second SQLite file, usually on the same volume.
Losing it loses the audit trail (the links in comments and statuses then answer 404), nothing else. Back it up with
the volume too; ferry never prunes it.

## Rotate secrets

For the two S3 keys, follow [S3 credential rotation](s3.md#rotate-s3-credentials).
The rules below concern the other service secrets.

| Secret | How |
|---|---|
| GitLab token | Replace the file at `FERRY_GITLAB_TOKEN_FILE`. It is re-read on use. No restart. |
| Webhook secret | Change it on the code host and in the service, then restart. Plan records are signed with a key derived from this secret, so existing plans stop counting: re-plan open changes. |
| GitHub App key | Replace the file and restart. |
| SSH CA, vault password | These live in OpenBao. ferry reads them per job. |

## Metrics

`GET /metrics`, Prometheus text format. `ferry_standby` is 1 while waiting for state
ownership and recovery, otherwise 0. On standby, queue depth, inventory-lock and deferred-host
gauges are omitted: this instance cannot read the owner's database or claim it is idle.
`/healthz` stays HTTP 200 with `standby: true` and `queued: null`; it is liveness, not readiness.

| Metric | Type | Labels |
|---|---|---|
| `ferry_jobs_total` | counter | `action` (plan, apply, unlock, drift, catchup), `result` (ok, failed, refused, skipped, error) |
| `ferry_jobs_by_trigger_total` | counter | `trigger` (webhook, schedule, cli), `action`, `result` |
| `ferry_job_duration_seconds` | histogram | `action` |
| `ferry_jobs_queued_total` | counter | `action` |
| `ferry_webhook_rejected_total` | counter | `reason` |
| `ferry_last_job_timestamp_seconds` | gauge | `action` |
| `ferry_standby` | gauge | 1 while waiting for ownership/recovery; otherwise 0 |
| `ferry_queue_depth` | gauge | |
| `ferry_locks_held` | gauge | |
| `ferry_deferred_hosts_pending` | gauge | (hosts an apply skipped because a guard deferred them, not caught up yet) |
| `ferry_deferred_hosts_overdue` | gauge | (of those, pending longer than `FERRY_CATCHUP_OVERDUE_HOURS`; alert on `> 0`) |
| `ferry_catchups_total` | counter | `outcome` (applied, deferred, superseded, not_clean, apply_failed, covered, not_merged) |
| `ferry_enabled` | gauge | `switch` (plan, apply, autoplan): 1 if enabled, 0 if switched off |
| `ferry_build_info` | gauge | `version` |

Job results:

| Result | Meaning |
|---|---|
| `ok` | Finished cleanly |
| `refused` | A gate said no. Nothing ran against the hosts. |
| `failed` | Ansible ran and was not clean |
| `skipped` | The change moved on or closed before the job ran |
| `error` | ferry could not finish. The service log says why. For a CLI run: the lease expired. |

Webhook reject reasons: `bad_auth`, `duplicate`, `stale`, `future`, `undated`, `bad_json`,
`foreign_repo`, `no_access`, `access_unavailable` (GitLab: the access check timed out or
failed), `intake_failed` (GitLab: ferry answered, then couldn't queue the job), `head_moved`,
`disabled`, `stopping`, `standby`, `queue_full`, `too_large`, `bad_request`.

Every label value comes from a fixed set. Usernames, commits, branches, error text, URLs and
credentials never appear in `/metrics`.

Per-host drift metrics are separate. ferry writes them on the managed hosts for node_exporter. See
[Drift](concepts.md#drift).

`ferry_job_duration_seconds` has no exemplars: `/metrics` is the classic Prometheus text format,
which can't carry them. To go from a slow job to its trace, use the trace id in `/jobs` or on the
change (below).

## Traces

`ferry serve` sends an OpenTelemetry trace for every job when an OTLP endpoint is configured. It's
off otherwise, and costs nothing.

- Install: the container image includes it; for a pip install, `pip install 'ferry[tracing]'`.
  With an endpoint set but the packages missing, ferry logs a warning and runs without traces.
- Configure with the standard OpenTelemetry environment:

| Variable | Meaning |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Collector base URL, e.g. `http://collector:4318` (ferry appends `/v1/traces`). Turns tracing on. |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | Full traces URL, used as is. Also turns tracing on. |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `http/protobuf` (default) or `grpc` (needs `opentelemetry-exporter-otlp-proto-grpc`). |
| `OTEL_SERVICE_NAME` | Default `ferry`. |
| `OTEL_RESOURCE_ATTRIBUTES` | Extra resource attributes, e.g. `deployment.environment=prod`. |
| `OTEL_SDK_DISABLED=true`, `OTEL_TRACES_EXPORTER=none` | Off, even with an endpoint. |

One trace per job. The root span `ferry.job` starts when the webhook arrived and carries the
action, repository, change number, head commit, inventory, trigger and result. Under it:

| Span | What it times |
|---|---|
| `ferry.intake` | Webhook arrival to queued: signature, dedupe, decision, the ack comment |
| `ferry.queue_wait` | Queued to picked up by the worker |
| `ferry.ack` | Editing the queued comment to "running", and replacing it with the result |
| `ferry.change_lookup` | Reading the change from the code host (open? head moved?) |
| `ferry.checkout` | `ferry.checkout.ref`: `default_branch` (ferry.yaml) or `change` (the exact commit) |
| `ferry.collections` | Installing the checkout's `requirements.yml` collections (`ferry.collections.where`: executor or local) |
| `ferry.changed_files`, `ferry.reach` | Plans: the change's files, and whether it reaches a host per inventory (before the lock) |
| `ferry.apply_checks` | Applies: every gate per inventory, before credentials |
| `ferry.scope`, `ferry.limit` | Changed files to hosts; resolving `--limit` |
| `ferry.lock` | Taking the inventory lock; `ferry.lock.conflict` |
| `ferry.credentials` | OpenBao login, SSH certificate, vault password file. Attributes: auth role and mount, SSH role, mount and TTL. Never a token, key, certificate or path. |
| `ansible.run` | `ansible-playbook`; host totals and exit code |
| `ansible.play <name>`, `ansible.task <name>` | Under `ansible.run`: per play and task, host count and changed, failed, ignored, unreachable, skipped and ok counts. Never arguments, results, messages or diffs. |
| `ferry.results.parse` | Reading the events file |
| `ferry.comment`, `ferry.status` | Posting to the change |

Play and task spans come from the times in the `ferry_events` file, which comes back from the
executor, so the executor needs no OpenTelemetry or collector access. ferry also sets
`TRACEPARENT` in `ansible-playbook`'s environment, so an Ansible OpenTelemetry callback you enable
yourself joins the same trace.

To find a job's trace: the trace id is in `/jobs` (`trace_id`) and at the foot of ferry's plan and
apply comments. In Grafana Tempo, `{ resource.service.name = "ferry" }` lists them all;
`{ resource.service.name = "ferry" && span.ferry.change = 42 }` finds one change's jobs.

Span attributes are a fixed set. Exceptions are recorded by type only, because their text can name
hosts and paths. Attribute names that look like secrets (token, password, secret, jwt, private
key) are dropped before export.

## Alerts

Starting points:

```promql
# ferry could not finish a job
increase(ferry_jobs_total{result="error"}[1h]) > 0

# jobs are piling up (use with "for: 15m")
ferry_queue_depth > 5

# someone is sending forged or replayed deliveries
increase(ferry_webhook_rejected_total{reason=~"bad_auth|stale"}[1h]) > 0

# applies have been switched off for a long time (use with "for: 24h")
ferry_enabled{switch="apply"} == 0

# a host has drifted from the default branch
ansible_drift_changed_tasks > 0

# a host/project has not been checked for two days (timestamp 0 means never checked)
time() - ansible_drift_last_run_timestamp_seconds > 172800

# one alert per host, based on its OLDEST project, not its freshest project
# retain job too if several scrape jobs share instance names
time() - min by (job, instance, inventory) (ansible_drift_last_run_timestamp_seconds) > 172800
```

With named projects, prefer the first staleness expression to identify the exact `playbook`.
Do not use `max` over timestamps or select one fresh series per host: another project may still be
stale. Also alert on recent failed or errored drift jobs, for example:

```promql
increase(ferry_jobs_total{action="drift",result=~"failed|error"}[2h]) > 0
```

Choose a window suited to the drift schedule. This also covers unknown targets with no host series
and report/storage errors; the raw counter alone is not an alert and does not reset after success.
Retain additional deployment/cluster identity labels in the per-host aggregation where needed.

## A deferred host is overdue

This catch-up runbook applies to legacy single-playbook deployments. Named-project applies report
and skip deferred hosts but do not add them to automatic catch-up tracking; arrange a fresh plan
and apply of that named project when its hosts are available. Drift checks every enabled project.

`ferry_deferred_hosts_overdue > 0`: a host an apply skipped (a guard deferred it) has not been caught
up within `FERRY_CATCHUP_OVERDUE_HOURS`. Open the skipping apply's audit page (linked from the apply
comment); its "Catch-up of deferred hosts" section says what happened at each re-check:

- **still deferred**: the guard still defers it (a very long job, or a check stuck on "unknown").
  Fix the check or wait; ferry keeps re-checking.
- **catch-up plan not clean** / **apply had failures**: the default branch fails on that host. Fix
  it in a change; that change's apply covers the host.
- Nothing after the merge: the change hasn't merged, or the service can't read its state.

To give up on a pending host, plan a change that covers it (its clean apply drops the host from the
list), or let a later commit on the default branch supersede it.

## Job history

```bash
curl -s 'http://ferry:8080/jobs?limit=20'
```

From 0.18.0 on, `active` lists this service's running and queued jobs in queue order,
including scheduled work but not independent `ferry run` clients. For example:

```json
{"active":[{"id":2,"action":"apply","state":"running","since":1798122354.76}],"jobs":[]}
```

`since` is the time the job entered that state in Unix seconds. The id is null without a
history record. A standby returns HTTP 503 without opening SQLite: retry on the owner. A busy queue lock
gives `"active": null`; neither response proves idle.
Only `[]` means no active service jobs at that instant. The history limit never hides active jobs.

`jobs` still lists the newest history records: action, change number, short commit, user, inventory,
result, start time, duration, trigger and `trace_id` (when [tracing](#traces) is on). Operator runs add the subject, display name, run id,
mode, limit, playbook, reason and certificate serial. See [`ferry run`](run.md#audit).

The history is bounded (`FERRY_JOB_HISTORY`, default 200) and holds no error text or refusal
reasons. Those go on the change and into the service log.

### Why a job was refused or failed

`cause` says why a job's `result` is `refused`, `failed` or `error`, as one of the values below. With
several reasons it is the first one, in the change's order, that ferry can name. It is null for `ok`, `skipped` and
`issued`, and for jobs from before ferry had this field. `reason` is something else: an operator's own words, or
ferry's note on an unlock.

| `cause` | What to do | Meaning |
|---|---|---|
| `approval_missing` | Act on the change or the command | Too few approvals that count, ferry's own rule or the code host's |
| `plan_missing` | Act on the change or the command | There is no plan to apply |
| `plan_outdated` | Act on the change or the command | The latest plan no longer fits the change or the config, or is too old |
| `plan_not_clean` | Act on the change or the command | The latest plan had failed, unreachable or blocked hosts |
| `not_up_to_date` | Act on the change or the command | The change is behind its base branch |
| `rebased` | Act on the change or the command | ferry had the change rebased instead: plan and apply the new head |
| `not_mergeable` | Act on the change or the command | The code host wouldn't merge the change now: a draft, conflicts, open discussions, requested changes or a required check |
| `head_moved` | Act on the change or the command | The change, or for an operator run the default branch, has a newer commit |
| `change_closed` | Act on the change or the command | The change is closed or merged |
| `wrong_base` | Act on the change or the command | The change targets a branch that ferry doesn't handle |
| `policy` | Act on the change or the command | The policy check found something |
| `not_allowed` | Act on the change or the command | That person may not do this here |
| `bad_request` | Act on the change or the command | The command or the request can't be carried out as written |
| `nothing_to_unlock` | Act on the change or the command | The change holds no lock to release |
| `inventory_locked` | Wait, then try again | Another change or run holds the inventory's lock |
| `hosts_deferred` | Wait, then try again | A guard deferred every planned host, or any host in a scope: all project |
| `earlier_run` | Wait, then try again | A run from before a restart may still be going |
| `inventory_blocked` | Look at the hosts first | The inventory is blocked after a run that was cut off |
| `cut_off` | Look at the hosts first | This run was cut off: no proof that Ansible ended by itself. After an apply the inventory is blocked |
| `timed_out` | Look at the hosts first | Ansible was stopped at the job's time limit. After an apply the inventory is blocked |
| `lease_expired` | Look at the hosts first | The operator run's lease ran out. After an apply the inventory is blocked |
| `merge_rules_unreadable` | Look at ferry, or at what it needs | ferry couldn't read the code host's merge rules, or the change's reviews and checks, for example without the permission |
| `collections_failed` | Look at ferry, or at what it needs | The collections of `requirements.yml` couldn't be installed |
| `credentials_failed` | Look at ferry, or at what it needs | ferry couldn't get the job's credentials |
| `config_invalid` | Look at ferry, or at what it needs | The default branch's `ferry.yaml`, or a file that it names, can't be used |
| `checkout_failed` | Look at ferry, or at what it needs | ferry couldn't check out the code |
| `code_host_failed` | Look at ferry, or at what it needs | The code host didn't answer, or answered with an error |
| `not_started` | Look at ferry, or at what it needs | Ansible could not be started |
| `state_not_saved` | Look at ferry, or at what it needs | ferry couldn't save its state |
| `switched_off` | Look at ferry, or at what it needs | Plans or applies are switched off |
| `restarted` | Look at ferry, or at what it needs | ferry stopped or restarted before the job was through. If an apply was running, `inventory_blocks` lists its inventory |
| `playbook_failed` | Look at the run's result | A task failed, or a host was unreachable or blocked by a guard |
| `other` | See the change or the service log | Something else, or ferry can't tell |

`playbook_failed` needs a task that failed or a host that was unreachable or blocked. If Ansible gave up by itself, for
example on a module that isn't installed, ferry can't tell whose fault it is and says `other`.

Later versions may add values: treat one you don't know like `other`.

## Upgrade

Run a second, development instance next to production and upgrade it first. Give it everything of its
own: its own config repository (a test repo whose inventory is only throwaway or canary hosts), its own
namespace or host, service identity, secrets-store role and policy, SSH principal and signing role, state
volume, webhook and hostname. Nothing it holds should let it reach production hosts, and nothing in
production should depend on it. Then:

1. Read the [changelog](../CHANGELOG.md) for the versions you are crossing.
2. Upgrade the development instance (steps 3-5 below on it).
3. Wait for the queue to drain (`/healthz` shows `"queued": 0`), or switch applies off first.
4. Deploy the new image tag for both the service and the executor. Keep them on the same version.
5. Check `/healthz` and `ferry_build_info`.
6. Prove it on the development instance: open a change in its test repo, `/ferry plan`, approve,
   `/ferry apply`, and check the host changed and the audit page (if enabled) opens. Only then
   repeat steps 3-5 on production.

In local-state mode the service has one owner, so an upgrade can cause a short outage for webhooks.
S3 copies can run active/standby; route to [`/readyz`](s3.md#route-to-the-active-owner). Do not count on
the code host to retry deliveries that arrive while it is down, and a manual redelivery more than
10 minutes late is refused as stale. Comment again, or push again.
A job that is running gets to finish if the runtime's grace period is long enough, and the defaults
usually are not: see [Stopping the service](serve.md#stopping-the-service). A job that was cut off does
not resume.

## Inventory blocked after a cut-off apply

A killed-at-limit apply or an apply found unfinished after a restart may have left a task running
on a remote host. ferry keeps a separate durable inventory block. Closing the change, `/ferry unlock`,
restarting, or pruning job history does not remove it. Applies from comments, catch-up, and
`ferry run --apply` refuse before credentials. Plans and scheduled drift remain available; check
mode is not a sandbox. Losing storage access alone does not create a block or stop an existing apply.

Before releasing, check the old controller/executor is stopped or has finished, and inspect the
named hosts for child processes, active service operations, package-manager locks, and partial
changes. Wait for the recorded job limit to pass; this waiting period alone is not proof that remote
tasks ended. Then a human account with apply access for that inventory comments on **any open change**:

```text
/ferry release staging CODE verified controller stopped and all remote tasks ended
```

The reason is required and recorded with the account, time, and cut-off run. Inventory
`apply.allowed_users` applies. Bot accounts are refused. ferry sees the account, not whether a
person or an agent is using it: an agent using a person's login is indistinguishable. Agents must
not use this command. A verified clean late result for exactly the run, job, inventory and full
commit clears the block automatically; failed or killed-at-limit results never do.

For service-dispatched jobs with no recorded job limit (including older unfinished jobs), the same command asks the executor's
idle probe to confirm that its previous job and cleanup have ended. If no executor is configured,
or it is busy or unreachable, the command refuses and says why. After checking the old execution
and remote hosts yourself, a person can explicitly accept an **unverified** release:

```text
/ferry release staging CODE --unverified stopped the old controller and checked every remote task
```

The flag does not bypass a recorded job limit that has not passed, apply access, inventory
permissions, the human-account check, or the required reason. It is recorded as unverified.
Setting a new timeout does not bound an old run. Never delete the state file or edit the database
to release a block.

An operator apply whose renewable lease expires without a finish report also blocks its inventory.
The remote operator CLI does not enforce the service job timeout, so release always requires `--unverified`, even for older rows with a service-derived deadline. A locally idle service executor cannot check that remote execution. Where known, refusal
and release answers also say **the run's certificate is valid until ...**. A frozen controller may
resume while its certificate is still valid: check the old execution before releasing. Neither
lease expiry nor certificate expiry recalls a remote task. An explicit finish report is a client assertion, not execution
attestation. A pending operator request that never returned credentials does not set a block.

**Plan again after the release.** Plans keep running while the inventory is blocked, but a task of the
cut-off run may change hosts after them. So `/ferry apply` takes only a plan that was started after the
release, on every change for that inventory.

`GET /jobs` includes `inventory_blocks`, with inventory, code, run id, job and time only (no hosts or
free-text reason on this unauthenticated endpoint). `ferry_inventory_blocks` is an unlabelled gauge
counting active blocks. Private logs and the refusal comment identify the run and known hosts;
unknown hosts are reported as unknown. Release records live in the state database independently
of job-history retention. With the audit store enabled, manual releases and clean-result clearing
also append who, when, reason, and verified/unverified status to the cut-off run's audit page.
A follow-up write failure leaves the release effective, logs a warning, and is retried; the state
row is authoritative. Older/CLI runs without an execution page get a clearly labelled follow-up-only
page, linked in the release answer, not an invented execution record.

Completion evidence is retired only when no running row or block needs it. Host evidence and
plan invalidations are retained while the change is open or blocked. Closed-change cleanup first
posts a signed unlock marker, so reopening cannot revive an old plan. A failed marker write retains
the evidence. The newest 200 releases already present in the audit store stay in state; unarchived
releases and releases awaiting a late-status correction are not pruned. Without an
audit store all release records stay in state. Preserve this database in backups. In S3 mode these rows are in the shared snapshot; releases
are saved before confirmation and audit follow-ups use the audit bucket. See
[S3 block recovery](s3.md#release-an-inventory-block).

These blocks belong to `ferry serve`'s state. The standalone GitLab CI driver uses code-host tag
locks, not this database, and does not gain cross-driver quarantine. Do not mix independent CI
applies with a service-managed inventory.

### Completion evidence and known limits

An apply blocks when Ansible is stopped or killed, including signals outside ferry and an operator
client stopped by Ctrl-C, SIGTERM or lost lease renewal. After a task starts, ferry requires the
callback's final `stats` event. A lost or truncated callback file blocks conservatively. A failed
playbook that ended by itself does not block. Older clients reporting `ok=false` without optional
finish `ended` block too; an older successful finish (`ok=true`) does not.

Without an executor, no watchdog enforces the job limit after ferry itself receives SIGKILL; Ansible may continue past the limit; eventual broken-pipe failure is not a watchdog. Downgrading to a ferry version without inventory quarantine leaves saved blocks unenforced because that version ignores them. An unfinished catch-up apply from 0.18.2 cannot be recognized on upgrade because that version persisted no apply-execution record for it.

Ansible ending by itself does not prove the hosts are quiet: a remote task may continue after a lost connection mid-task, the task's own `timeout:`, or `async` that nobody waits for. The quarantine scope for these three cases remains an open decision.


### Releasing a block in run-only mode

`ferry run --release INVENTORY --code CODE --reason "checked old execution and hosts"` authenticates with the
same identity JWT and global/inventory `run_allowed` rules as an apply. It needs no local clean
checkout, playbook or SSH key. The service records who, when, why and which cut-off run was released.
A recorded service-dispatch job deadline must have passed; `--unverified` cannot bypass it.
A service-dispatched job without a limit needs executor-idle confirmation or `--unverified`.
An operator run always needs `--unverified`: its remote execution has no enforced service job
limit, and the local executor cannot check it. Inspect the old execution and hosts first. Plans remain available while blocked. API 9 advertises `run.release_code`
only in run-only mode. In webhook mode the open-change comment remains the only release route.
The service sees the authenticated account, not whether a person or an agent uses it.

### Releasing the exact block

Every new block has its own public eight-hex code, even when the same run is blocked again.
Copy the complete command from the refusal or `/jobs`: `/ferry release INVENTORY CODE REASON`,
or in run-only mode `ferry run --release INVENTORY --code CODE --reason TEXT`. A release names
only that block. Missing, wrong, and previously released codes cannot release another block.
The first word after the inventory is the code: to give a reason beginning with eight hex
characters, put the current code before that reason. Codes are not secrets or authorization;
apply access, human-account checks, deadlines, idle confirmation, reasons and audit still apply.
The audit keeps the code and cut-off run id. Startup assigns codes to old-format rows without
changing their cut-off times. `/jobs` shows inventory, code, run and time; metric labels never do.
