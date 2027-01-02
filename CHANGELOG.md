# Changelog

All notable changes to ferry. Versions follow [semver](https://semver.org); tags are `vX.Y.Z`.

## [Unreleased]

## [0.24.0] - 2027-01-01

### Added

- **Plan with extra variables** (#254): on named projects, allow names with `extra_vars` in the default
  branch and use `/ferry plan -e NAME=VALUE` or JSON; apply reuses those values and leaves the project incomplete
  until a plain plan/apply or qualifying plain unchanged/no-host plan. Service commands only; never use secrets:
  values are visible in the comments; plan again after changing a list, and before returning to 0.23.0 remove
  the new allowlists and make fresh plain plans ([configuration](docs/configuration.md#allowed-extra-variables)).
- **Run interdependent project hosts together** with per-project `scope: all` (#255).
  Host/group variables known to be disjoint from the project's play hosts get a no-host plan; uncertain
  membership keeps the project in scope.
  `--limit` is refused and a deferred host prevents apply. A plan and its apply record which hosts their plays
  targeted and whether a task filter was in effect. The gates open only for an unfiltered plan, and an apply of the
  same hosts: with `--tags`, `--skip-tags` or a filter from `ansible.cfg` or the environment, the project stays
  incomplete. Enabling the setting requires a fresh plan;
  absent settings preserve existing behavior and digests. Remove the key and re-plan before downgrading to 0.23.0.

- **The image is signed.** GitHub attests which workflow and commit built it, and the SBOM hangs on the signed digest.
  How to check it: [Container image](docs/serve.md#container-image). No key to manage.

### Changed

- **Breaking: with named playbooks, the drift metrics have a `playbook` label, and drift checks every project** (#253),
  not only the first. Each host still has one file, with the series of all its projects. An alert that is quiet as soon as
  one series per host is fresh now hides a project that isn't checked any more: use the oldest one,
  `time() - min by (job, instance, inventory) (ansible_drift_last_run_timestamp_seconds) > 172800`.
  `drift: false` on a project leaves it out; `autoplan: false` doesn't. Without `playbooks`, nothing changes.
  - A project that couldn't be checked on a host, or whose check failed, keeps its old time there; one that never was has the time 0. Failed-task counts and commit information are new.
  - The job is `failed` when one project is, and the others are still checked. `/jobs` has a row for each project.
  - A drift run takes as long as all projects together. The job limit counts for each run of Ansible, so the lifetime of the
    SSH certificate has to cover the sum.
  - Open plans stay valid. Take `drift` out of `ferry.yaml` before you go back to 0.23.0, which doesn't know the key.

### Fixed

- **With named playbooks, `failed` and `refused` say what happened** (#250), in `GET /jobs`, in `ferry_jobs_total` and on a
  job's page. An apply that failed or was cut off at one playbook was counted as `refused` when another playbook had
  nothing to apply or wasn't run because of it, so an alert on `failed` missed it. The other way round, a job that a gate
  refused as a whole (inventory locked or blocked, an unknown `--playbook`) was counted as `failed`. So was, with or
  without named playbooks, a catch-up on a blocked inventory. `cause`, the comments and the statuses were right. Nothing to do; an alert on `failed` can fire where it was silent before.
- **Interrupted jobs keep their selected playbook:** after a restart, stopped comments and job history retain
  `--playbook` even when no extra variables were used.

### Downgrade to 0.23.0

- Tested in an isolated GitLab/S3 rehearsal only. A live downgrade with an unresolved
  inventory block was not tested; do not downgrade while a block remains unresolved.
  In a separate isolated S3 test, 0.23.0 preserved an open block written by the
  0.24.0 candidate, refused applies while it remained open, and let an operator release it.
- Before starting 0.23.0, remove the per-project `drift`, `extra_vars` and `scope`
  keys from `ferry.yaml` on the default branch. 0.23.0 rejects the entire file if any
  of those keys remain. Then update open changes from the default branch and make
  fresh plans on 0.23.0 instead of reusing plans made with the new settings.

## [0.23.0] - 2026-12-29

### Added

- **`GET /jobs` says why a job was refused or failed**, in the new field `cause`: one of a fixed set of values, for
  example `approval_missing`, `inventory_locked`, `collections_failed` or `playbook_failed`. They tell apart whether to act
  on the change, wait, look at the hosts, look at ferry, or look at the run. The text of the reason stays on the change and
  in the service log, because `/jobs` has no login. `reason` is unchanged. The state file gets one column, which
  0.21.0 and 0.22.0 ignore if you go back. See
  [why a job was refused or failed](docs/operations.md#why-a-job-was-refused-or-failed). (#246)

### Changed

- **GitHub: a refusal over a missing App permission names the second step.** Granting the permission to the App isn't
  enough: its installation has to accept it too. (#246)

### Documentation

- How to install collections [from Git when Ansible Galaxy is down](docs/serve.md#without-ansible-galaxy). (#246)
- Put `FERRY_EXECUTOR_COLLECTIONS` on [storage that outlives a restart](docs/serve.md#keep-the-cache-across-restarts):
  the default is under `$TMPDIR`, so every restart needs the collections' source again. (#246)
- GitHub: [a new App permission also has to be accepted](docs/backends.md#create-the-app) by the installation. (#246)

## [0.22.0] - 2026-12-29

### Changed

- **A change without a diff now says what would happen.** Many modules (downloads, mounts, services, package
  repositories) report "changed" and no diff. The comment, the full report and the audit page then name what the task
  was asked to do, from a fixed list of arguments per module. Commands show an ordinary program's name only. See
  [secrets handling](docs/security.md#secrets-handling). (#243)

### Fixed

- **A failed collection install shows its reason.** When the server answered with an HTTP error, the
  message now starts with it. Long warnings used to push it out. (#243)
- **GitHub: a branch protected only by rulesets no longer needs "Administration: read".** GitHub calls such a
  branch protected too, so ferry asked for its classic protection, got a 403 and refused every apply. It now
  asks only when GitHub doesn't say that classic protection is off. With classic protection, or when GitHub's answer
  leaves it open, ferry still refuses until it can read the rules. (#244)

### Documentation

- GitHub can move an approval to a new head by itself when the pull request's diff is unchanged, and ferry counts
  it. See [approvals](docs/security.md#an-unreviewed-commit-gets-applied). (#244)

## [0.21.0] - 2026-12-29

### Upgrade notes

- **An existing S3 installation starts as before**, from its lease. The next copy that takes over writes one new object,
  `owned`, next to `lease` and `state`. If your policy names single objects, allow `s3:PutObject` and `s3:GetObject`
  for it before the upgrade; otherwise no copy becomes ready.
- **`ferry serve` no longer stops on empty buckets.** If you expected an existing state there, read the warning in
  the log: it names the endpoint, the buckets and the prefix that were set up. This also holds when you come from
  file-backed state and its volume is not mounted: that state is not imported, and Ferry starts empty.

### Changed

- **The first start on S3 sets up the empty state itself**; `ferry s3-init` before it is no longer needed. Ferry
  does it only where nothing of an installation is: no lease, owned state, `owned` mark, switches or audit records
  under the prefix, and no other lease in the state bucket, which would point to a wrong `FERRY_S3_PREFIX`. Otherwise it
  refuses to start and names what it found. Copies can start together, and a setup that was cut off is finished by
  the next start. The key needs `s3:ListBucket` on the state bucket, which the permissions table lacked. See
  [the first start](docs/s3.md#the-first-start).

## [0.20.0] - 2026-12-29

### Upgrade notes

- **Point the load balancer at `/readyz`, not `/healthz`.** Standbys can pass liveness,
  but only the active copy admits webhooks. If a `/ferry` comment receives no answer while
  no copy is ready, send it again once service is back. Handover may take seconds after a
  normal stop or about a minute after a crash; the service does not replay missed commands
  ([#217](https://github.com/jfryman/ferry/issues/217)).
  See [routing and takeover](docs/s3.md#route-to-the-active-owner).
- **A cut-off apply can now block further applies to its inventory, including with file-backed
  state.** In S3 mode, takeover also blocks an inventory when the former owner left a plan, drift
  run or catch-up that may still be running. Plans and scheduled drift remain available.
  Find the current eight-hex code in the refusal or `/jobs`. Check the old controller, executor
  and affected hosts, and wait for any recorded job deadline. Then a human with inventory apply
  access can comment `/ferry release INVENTORY CODE REASON` on an open change. In run-only mode,
  use `ferry run --release INVENTORY --code CODE --reason TEXT`. For a block from a former owner's
  check run, explicitly acknowledge that Ferry cannot verify the old run with `--unverified`.
  Plan again after release. A deadline is not proof that remote tasks have stopped.
  See [file-backed recovery](docs/operations.md#inventory-blocked-after-a-cut-off-apply)
  and [S3 recovery](docs/s3.md#release-an-inventory-block).
- **Upgrade the service, executor and CLI together.** Wait for active jobs to finish before
  replacing them. For run-only release commands, put the new service in place before using the
  new CLI. Do not downgrade to a release that ignores inventory blocks. Disable the image's
  Docker health check on a standalone executor container: it checks the service listener,
  which the executor does not run.
- **An upgrade alone does not invalidate a 0.19.0 plan** when keeping existing state and the
  same legacy single-playbook configuration. Existing head, access and inventory checks
  still apply, and a block release requires a fresh plan. Changing to named playbooks or
  starting with empty S3 state requires planning again.
- **S3 is opt-in.** Without `FERRY_S3_ENDPOINT`, keep using file-backed state with the same
  storage configuration. This release does not carry file-backed state over to S3. If
  switching, first wait until there are no jobs, locks or blocks, initialize empty state
  with `ferry s3-init`, and make fresh plans for open changes. The
  state bucket must never have had versioning enabled, and the endpoint must enforce conditional
  writes (`If-Match` and `If-None-Match`). Apply starts require a fresh state save and switch
  read within the same three-second window; sustained high latency can also time out webhook
  admission. See [S3 latency limits](docs/s3.md#observed-s3-latency). Set a finite positive
  `FERRY_JOB_TIMEOUT_MINUTES` and both S3 credentials: `FERRY_S3_ACCESS_KEY_ID` and
  `FERRY_S3_SECRET_KEY`, or the corresponding `_OPENBAO` sources.
  See [S3 setup and requirements](docs/s3.md) and [going back to state in files](docs/s3.md#going-back-to-state-in-files).

### Known and open

- **Releasing safely:** use a human account, not an agent using a human login
  ([#223](https://github.com/jfryman/ferry/issues/223)); a remote task can outlive a timeout
  ([#227](https://github.com/jfryman/ferry/issues/227)). Also open: inventory names containing
  slash in release comments ([#229](https://github.com/jfryman/ferry/issues/229)),
  release close to the recorded deadline ([#231](https://github.com/jfryman/ferry/issues/231)),
  and requiring unverified release when no executor can verify a cut-off apply
  ([#236](https://github.com/jfryman/ferry/issues/236)).
- **Recovery and reporting:** tighter saved start/end evidence for check runs
  ([#230](https://github.com/jfryman/ferry/issues/230)), clearer refused-save and takeover messages
  ([#232](https://github.com/jfryman/ferry/issues/232), [#233](https://github.com/jfryman/ferry/issues/233)),
  file-backed catch-up lock and status recovery ([#234](https://github.com/jfryman/ferry/issues/234)),
  and an operator check run outliving its lease ([#235](https://github.com/jfryman/ferry/issues/235)).
  See [S3 limits](docs/s3.md#limits-to-keep-visible).

### Security

- **Operator freezes survive S3 takeover**: `ferry switch` uses a separate conditional S3 object
  in S3 mode. Applies, catch-up and operator credentials require a fresh readable switch;
  local off files still take precedence. Grant read/write access to `switches`, without delete.

- **S3 applies require fresh durable running evidence**: receipt checks precede dispatch,
  configured certificates must cover the job limit, and operator issuance checks ownership
  again before signing and returning credentials. Upgrade the executor with the service
  to enforce the suspend-aware latest-start deadline; older executors ignore it.

- **Releases name the exact current block** (#208): each block gets a fresh public eight-hex code.
  Copy `/ferry release INVENTORY CODE REASON`, or `ferry run --release INVENTORY --code CODE --reason TEXT`.
  Old comments and old codes cannot release a replacement block; existing authorization and recovery
  checks still apply. `/jobs` includes the code; metrics do not. API 9 advertises `run.release_code`.

- **Stopped operator applies and interrupted Ansible block their inventory** (#208): finish now
  reports whether Ansible ended by itself, independently of task success (API 7, `run.ended`).
  After a task starts, the callback's final stats must have been read. Failed older-client finishes
  without `ended` block conservatively. Upgrade service, executor and CLI together.

- **A plan made before a block was released isn't applied after it**, on any change for that
  inventory: a task of the cut-off run may have changed hosts in between. Plan again.
- **Cut-off applies quarantine their inventory**: service applies killed at the job limit or found
  unfinished after restart now block further comment, catch-up and operator applies before credentials.
  The block survives unlocks, change closure and history pruning. A human with inventory apply access
  must check the hosts and use `/ferry release INVENTORY CODE REASON` after the recorded limit; an exact
  signed clean late result may also clear it. Expired operator apply leases block too. Older unfinished
  service applies without a recorded limit require executor idle confirmation or an explicit human
  `--unverified REASON` release; operator runs without a limit require `--unverified`. Failures proven to occur before Ansible starts do not block.
  Releases are retried into the run's audit follow-ups, and retired safety evidence is bounded.
  Upgrade the service and executor
  together. See [the recovery runbook](docs/operations.md#inventory-blocked-after-a-cut-off-apply).

- **S3 state requires a never-versioned bucket** (#210):
  state ownership requires `s3:GetBucketVersioning`; enabled and suspended
  versioning, including object lock, are refused. Live checks permanently close
  this process's new-work gates on a non-off answer; running work is preserved
  as far as the store accepts it. Recovery requires stopping all copies and
  copying state to a new never-versioned bucket. Keep bucket administration separate from ferry's credentials: changes
  may take about 60 seconds to detect. Five minutes without a readable off
  answer temporarily closes new-work gates until off is readable again, without
  delaying lease renewal; the permanent non-off latch remains separate.
  Separate audit buckets may still retain versions. Conditional-write probes now
  race eight writers as well as checking sequential conditions.

### Added

- **S3-backed active/standby services**: initialize an empty namespace with `ferry s3-init`,
  then run copies against the same state bucket and prefix. SQLite working copies are private
  and disposable; there is no local-state fallback. Use a never-versioned state bucket and
  a separate retained audit bucket. See [setup and operations](docs/s3.md).

- **S3 audit storage is connected to service recovery**: sealed reports, a shared
  bounded index and job pages survive takeover; node-local live output does not.
  Pending audit records are named explicitly in comments and retried.

- **Run-only services can release inventory blocks** (#208): use
  `ferry run --release INVENTORY --code CODE --reason TEXT` (optionally `--unverified`). The authenticated
  operator needs the inventory's run access; deadlines, idle checks and release audit are shared
  with comment releases. API 9 advertises `run.release_code` only in run-only mode. Upgrade service first;
  webhook services still require `/ferry release` on an open change.
- **Named playbook projects with independent plans** (#191): configure `playbooks` as ordered
  `{name, path, inventory?, autoplan?}` mappings and select a project with `-p`/`--playbook NAME`
  on plan or apply. Bare/automatic plans cover affected automatic projects. Bare apply selects
  every affected automatic project and only manual projects with trusted current-head plans,
  prechecks every selected project, then runs them in project YAML order across inventories.
  Omitted manual projects are listed with explicit plan commands and keep the aggregate
  `ferry/apply: <inventory>` gate closed until applied or qualifying as nothing to apply.
  Replanning one project retains sibling plans, and shared inventory locks survive apply.
  Drift still checks only the first project; named projects are not deferred-host/catch-up tracked.
  Legacy `playbook`-only configuration keeps the 0.18.2 config digest, so this feature alone does
  not invalidate its plans. Switching to or changing named-project configuration requires a new
  plan. Use `playbooks` or `playbook`, not both; entries in `playbooks` must be mappings rather
  than path strings.

- **Webhook readiness probe**: `/readyz` on the webhook port matches admission, including
  stopping, standby and unavailable S3 ownership. Use it for load-balancer routing;
  `/healthz` remains liveness and still answers on a standby.

- **S3 callers can bound unsaved audit memory** (#210): `forget_record(key)`
  discards a run or follow-up's local retained write without deleting remote
  records. Already-sent unresolved writes may still land; they remain create-only.

### Changed

- The service now requires `cryptography>=51.0.1` (#133); the artifact-upload action was updated (#132).

### Fixed

- **An error no longer ends the worker**: it's logged and the next job runs. Before, ferry went on taking
  comments without running anything.
- **Post-enqueue publication failures keep deduplication intact**: redelivering the same
  command cannot dispatch another apply, including after an ownership handoff.
- **Delayed queued statuses cannot overwrite the same job's later status**:
  durable status claims order queued before later publication, as well as newer job identities.
- **Operator releases do not rely on an unenforced service timeout**: remote operator
  runs require explicit `--unverified`, including older service-derived deadline rows.
- **Legacy contextless jobs and pre-start save errors recover without changing local
  status semantics**: rows without a change/commit do not require code-host lookup.


- **Release replies name the evidence, not a host-safety guarantee**: job-limit expiry,
  executor-idle confirmation, or an explicit unchecked release. Interrupted and limited
  applies name the block and recovery command; tasks may still be running on the hosts.
  Unauthorized release refusals do not disclose block details.


- **Takeover ends the former owner's queued and running commit statuses**: unknown applies stay
  failed, transient status failures retry before recovery closes the job, and exact clean late
  evidence can correct only its unsuperseded inventory status. A human block release still needs
  a new plan and does not report apply success.

- **Local preparation failures do not quarantine an inventory** (#208): temporary-directory,
  callback-file and job-environment OS errors carry explicit pre-dispatch proof before `Popen`.

- **Recovery limits are explicit** (#208): the runbook covers the missing watchdog after a local
  service kill, downgrades, 0.18.2 catch-up execution records, and the still-open remote-task scope.

- **A cut-off apply names its block and recovery command** (#208): result comments, restart notices
  and job pages say how to release the inventory instead of suggesting an immediate apply retry.

- **A blocked catch-up waits before retrying** (#208): pending hosts get the same retry delay as
  a locked inventory, rather than producing a failed history row on every scheduler tick.

- **Releasing the same run twice keeps both explanations** (#208): a repeated block can be released
  again, and each release has its own retryable audit record, including during an audit-store outage.

- **A reporting outage no longer quarantines a finished apply** (#208): ferry saves Ansible's
  ending before posting its result and retires running evidence only after that save succeeds.

- **New applies are not mistaken for abandoned older jobs** (#208): their first running save
  includes dispatch tracking, and legacy recovery runs only at startup. No operator action needed.
- **Imported playbooks with `..` paths target their own plays' hosts** (#191): import paths are
  normalized before matching changed files, including in legacy single-playbook mode. This is an
  exception to unchanged legacy behavior: a changed imported playbook reached through `..` no
  longer widens the plan to every host. Re-plan affected open changes before applying them.
- **Unresolved imports no longer hide changes from sibling projects** (#191): ferry disables
  foreign-playbook file exclusion if any configured import graph, including the current project's,
  contains a templated, missing, symlinked or outside-repository path, or a playbook that cannot
  be parsed to a nonempty play list. Such files can widen scope rather than
  being omitted as another project's files.
- **Interrupted named-project jobs close after a push** (#191): if the old head can no longer be
  checked out, recovery skips its statuses, reports the missing project results and closes the
  job as an error. Checkout failures at the unchanged head remain retryable. Inventory results
  include aggregate project reasons for job-page consumers.
- **Named projects with deferred hosts keep the inventory merge gate closed** (#191): skipped
  or deferred hosts reported by apply keep that project/inventory incomplete across pushes and
  replans. Clear it with a full successful nondeferred apply, or a full nondeferred plan qualifying
  as nothing to apply. Full means no user `--limit`, `--tags` or `--skip-tags`; change-derived scope
  still counts as full. If the plan deferred hosts, make a new plan once they are free; if they
  deferred during apply, apply it again once they are free, or plan it again, before merging.
  Named projects have no catch-up.
- **Inventory statuses include sibling projects and head changes** (#191): the plan status includes
  failed current-head sibling plans, including manual projects. The apply gate uses the batch's
  starting changed-file list and cannot succeed if the head has moved; re-plan the newest head.
- **Planning continues after a project fails** (#191): later selected projects still get plans,
  and the CLI exits nonzero if any project failed. Apply still stops on failure and reports later
  projects as not run. Plan notices also identify unused roles and, under `ferry serve`, projects
  absent from the trusted default-branch configuration that cannot yet be planned.
- **Explicit CI project selection survives automatic pipelines** (#191): `ferry plan -p NAME`
  keeps its selection in `push` and `merge_request_event` pipelines; only the `FERRY_PLAYBOOK`
  environment default is ignored there. Task-tag selector behavior is unchanged.
- **No-host replans release only unused inventory locks** (#191): service and CI plan batches
  retain the lock after any apply or signed apply-start record, including a failed or interrupted
  apply, and while a sibling has a current nonempty plan. Otherwise a no-host batch can release
  its change's unused lock. After an apply starts, the lock remains until the change closes,
  merges or explicitly unlocks.
- **Named-project results survive a restart without completing missing siblings** (#191): signed
  batch metadata records the selected inventory/project pairs before credentials are fetched.
  Recovery preserves posted results, names projects without final results, and recomputes the
  inventory apply gate. An interrupted retry cannot reuse an older selected sibling's success;
  results marked `unsaved` keep the gate closed. Recovery never reruns Ansible.

- **Healthy S3 saves no longer remove the owner from readiness**: HTTP admission
  uses confirmed lease freshness while execution and certificate checks remain strict.
  Webhook storage waits are bounded to eight seconds; an unconfirmed write returns 503,
  with its delivery keys rolled back before admission resumes. Never-owned standbys
  no longer warn that S3 is unavailable; failed established owners exit once without
  a misleading startup traceback.

- **Expired idle S3 owners exit even behind a hanging gateway** with one error reason
  and a nonzero status. Health no longer advertises an unusable copy as active;
  losing a standby lease race instead retries with a fresh identity.

- **S3 readiness pauses trigger catch-up scans**, including refused deliveries and recovery
  during an existing scan. Several pending requests share a scan without losing later requests.

- **S3 recovery keeps completed work ahead of publication**: immutable dispatch evidence
  precedes completion state and result comments; outages retry without killing Ansible.
  Fenced copies archive their late result without updating state and exit nonzero.
  Startup, takeover and storage recovery scan current open heads and known closures;
  missed command comments must be repeated.

- **S3 state refuses starts after an uncertain release** (#210): missing snapshot
  inputs are no longer created, WAL snapshots restore without sidecars, and an
  incompatible state is checked before claiming its lease. Confirmed save callers
  return independently of later saves; refused audit records do not block the
  remaining flush. Interrupted setup now explains safe recovery into a new bucket.

- **S3 keys reload after authentication failures**: only the two S3 key sources reload
  in the background, at most once per minute across state and audit transports,
  including failed attempts. The pair changes atomically; unresolved writes keep
  their original identity. Other startup secrets are unchanged.

## [0.19.0] - 2026-12-28

Follow a plan or apply from its first comment to its end, and restarts that say what really happened. No new
setting, and plans made by 0.18.x stay valid. From 0.18.2, upgrade as usual: wait until `/jobs` shows
`"active": []`, then replace the service and its executor together. From 0.18.1 or earlier, follow
[the upgrade steps](docs/serve.md#upgrade-from-0180-or-0181) first. What you will notice:

- **Comments and commit statuses link a page**, if audit pages are on. Its address is below `/runs/job/`. If
  your proxy lists single paths instead of `/runs/`, let `/runs/job/<id>`, `/runs/job/<id>/<run>` and what is
  below them through, behind the same login. The pages stream, like the live view of a run.
- **After a restart, a comment, its statuses and `/jobs` say the same.** A result that was already posted
  stays. If a script waits for "may have stopped part-way", it now sees that only when the result is missing.
- **`/ferry unlock` right after a restart can be refused.** It waits until the executor is idle; comment again
  then.
- **Without an executor, the lock of a change that was closed before the restart can stay.** ferry can't tell
  whether its last run is still going. The log names the change and the inventory:
  [release it by hand](docs/operations.md#release-a-stuck-lock).
- **A plan or apply doesn't start if the state file can't be written**, on a full disk for example.

The package also contains a client for S3 storage (#206). Nothing uses it yet, and there is nothing to set.

### Added

- **One link per plan and apply, from the first comment on** (#198): with audit pages on, the "queued"
  comment already links a page that says how many jobs are ahead, then what ferry prepares, then shows
  the run, and then how the job ended: the run's record, or what that doesn't say. It moves on by itself,
  under one address. Several inventories get an overview that leads to each. A job that is refused, fails, has nothing to plan or is cut off by a restart ends there with
  the reason its comment gives. The page is `<FERRY_AUDIT_URL>/runs/job/<id>`, behind the same login as
  the records; a proxy that lets `/runs/` through needs no change. After a restart it says what the comment
  says. While the change can't be read or told yet, the page says that its comment may be out of date.
- **Commit statuses link that page** (#198), and the record of their inventory once there is one, on GitHub
  and GitLab. Before, they had no link. An apply that couldn't be saved completely has a red status and a
  green record: its status links the job's page, which says why.

### Changed

- **The "running" comment links the job instead of the run** (#198), and says since when each inventory runs.
  Links to `/runs/<id>` in older comments keep working. If you read comments with a script, the
  result comment's `🔒 Audit:` link is as before.
- **An open page survives a restart behind a proxy** (#198): when the stream ends with an HTTP error, the page
  asks again after 5 to 60 seconds. Before, it stopped until you reloaded it.
- **Without audit storage, ferry says so once at startup** (#198), with `FERRY_AUDIT_DB` and
  `FERRY_AUDIT_URL`, which turn on the pages and the live view. Comments and statuses are as before then.

### Fixed

- **A webhook that failed can be redelivered** (#195). If the code host's API failed while ferry checked who
  may plan, for example, ferry still counted the delivery as seen: a redelivery got "duplicate delivery", and
  nothing ran. Now it runs, on GitHub and GitLab. A delivery whose job was queued still runs only once. A
  refused comment stays refused, even if ferry's reply couldn't be posted: comment again to ask again.
- **A restart no longer writes over a result that was already posted** (#194). If ferry was killed between
  posting a plan's or apply's result and saving it, the next start replaced the comment with "may have
  stopped part-way", and a plan had to be run again. Now the start reads the change first. A result signed
  for that job stays, its commit statuses are set, and `/jobs` shows how the job ended. If only some
  inventories had a result, ferry names them. If the comments can't be read, nothing is changed and ferry
  tries again every minute. What was applied, planned or refused in the meantime keeps its status.
- **A kill after an apply no longer loses its deferred hosts** (#194). They, and the commit that was applied,
  are now saved before the result is posted, so catch-up after the merge still finds them. If an apply by
  0.18.2 or earlier was cut off there, the next start names the hosts that need a new plan.
- **An apply whose deferred hosts couldn't be saved no longer counts as done** (#194). With a full disk, for
  example, the comment said "applied", the status was green, and nobody heard that the skipped hosts would
  never be caught up. The comment now says that the apply ran, names those hosts and asks for `/ferry apply`
  again before the merge. The commit status is a failure, `/jobs` shows `error`, and a `/ferry apply` for
  several inventories stops there.
- **A plan with deferred hosts no longer passes `ferry/apply` by itself** (#194). With
  `apply.auto_pass_unchanged`, a plan that changed nothing on the other hosts set the status to success, and
  the deferred hosts were never caught up. Such a change now needs its `/ferry apply`.
- **An apply no longer starts when ferry can't save that it runs** (#197). With a full disk, for example, the
  apply ran, and the next start said "Nothing ran" over its result. Plans and applies now stop there, before
  credentials are fetched, and say so on the change. Free the disk, then comment again. This holds for
  automatic plans into a branch from `base_branches` too, also for the first one after a start.
  An unwritable file could also end ferry's worker, so that no job ran until a restart; it goes on now.
- **A short `FERRY_JOB_HISTORY` no longer drops jobs that wait or run** (#194). The setting counts finished
  jobs only.
- **A waiting job hears that ferry stopped, even if the code host was away at that moment** (#194). The next
  start tells it then. Before, the job was closed without a word.
- **A job whose end couldn't be saved is closed as soon as the state file can be written again** (#194). It
  stayed open until the next restart, which then told the change that it had interrupted the job.
- **A restart no longer loses the unlock of a closed or merged change** (#196). It was only in memory. If ferry
  stopped first, or couldn't write its state file, the lock stayed until another change was planned on that
  inventory: scheduled drift skipped it, and `ferry run` was refused. Now ferry tries again, also after a
  restart, unless the change was reopened. It waits until the executor says that no plan or apply from before
  the restart is still going. Without an executor (`FERRY_EXECUTOR_SOCKET`) ferry can't know that: the lock
  stays, and the log says so. In `/jobs` such an unlock has `"reason": "closed"`. Locks that an earlier
  version left behind stay: another plan on that inventory takes them over.
- **`/ferry unlock` works on a closed or merged change** (#196). It was refused there, though such a change can
  hold a lock. Right after a restart it is refused until the executor is idle.

## [0.18.2] - 2026-12-28

One fix. No new setting, and plans made by 0.18.1 stay valid. This upgrade needs a full stop: drain, stop
every old copy, then start the new one. Follow
[the upgrade steps from 0.18.0 or 0.18.1](docs/serve.md#upgrade-from-0180-or-0181).

### Security

- **Only the state owner opens either database** (#192). Replacements wait without reading, migrating or
  opening state, operator leases or audit storage; standby database routes return 503 and health
  and metrics no longer imply idle. Both code hosts and run-only are covered. Shutdown closes
  handlers and connections before releasing ownership, and disconnects clients that are still
  open after five seconds. Affected: services through 0.18.1 using
  overlapping instances on the same files. Upgrade after draining and stopping every old copy;
  do not perform an overlapping upgrade from those versions. Network storage remains unsupported.

### Changed

- **Audit storage uses SQLite's DELETE rollback journal instead of WAL** (#192). Keep existing WAL/SHM
  sidecars during upgrade: SQLite recovers committed data before changing modes under ownership.
  Stop external SQLite readers before starting; a blocked conversion fails startup. No setting
  or plan-digest change is needed. See [upgrade and stopping](docs/serve.md#stopping-the-service).

## [0.18.1] - 2026-12-25

Fixes only. Nothing to change when you upgrade from 0.18.0: no new setting, and plans made by 0.18.0
stay valid. Coming from 0.17.5 or earlier, follow the
[first upgrade steps](docs/serve.md#first-upgrade-from-0175-or-earlier) of 0.18.0.

### Fixed

- **A plan that the static policy refuses no longer takes the inventory lock or fetches credentials
  first** (#84). A free inventory stays free for other changes, and a lock that is already held is
  left as it is. The refusal comment and the `ferry/plan` status are the same as before.
- **A plan that hits the job timeout now says so, with the time limit, even when some hosts had
  already reported** (#165). Before, the comment said the plan wasn't clean and gave no reason.
- **When an upgrade changes ferry's defaults, the refused apply now says that this can be the reason**
  (#81): "effective config changed since the plan (ferry.yaml or upgrade defaults): re-run the plan".
  It used to blame `ferry.yaml` alone. If you match this text in a script, update it.

## [0.18.0] - 2026-12-24

### Changed

- **Breaking: first upgrade from 0.17.5 or earlier: pause new work, including schedules.** Wait until
  all work finishes using the [read-only check and drain steps](docs/serve.md#first-upgrade-from-0175-or-earlier).
  On 0.17.5, `/jobs` hides unfinished work. Stop the old service, then start the new one.
  In Kubernetes, RollingUpdate can mark a job stopped while the old pod still runs it.
  Use `spec.strategy.type: Recreate` **after** waiting: Recreate alone can interrupt an apply (#176).
- **Breaking: keep the state file on local storage used by only one machine.** Network drives are
  unsupported even if locking seems to work: ferry can't tell if two machines got the same lock.
  Ferry creates `<state file>.owner` beside the database. Lock errors stop startup. On later
  upgrades, replacements return 503 for new work until ownership and recovery are complete (#176).
- **Breaking: in GitLab, HTTP 202 means received, not queued.** Check the merge request for the
  result. If GitLab can't confirm access within four seconds, ferry refuses the request
  and queues nothing. If no reply arrives, check the logs before retrying. GitHub's
  response is unchanged (#173).
- **Linux startup warns on recognized network drives.** Move `FERRY_LOCK_DB` to local storage.
  The warning does not block startup, and silence does not prove the drive is local (#178).
- **From 0.18.0 on, `/jobs` shows queued and running service jobs.** Check `active` for
  each job's state and when it began. The `jobs` history is unchanged (#179).
- **Matching plan requests share one run.** If a plan for the same commit and options is
  queued or running, the reply links to that plan instead of posting a second result.
  A whole-change plan can cover a single inventory.
  If it skips that inventory, ferry tries to queue your request separately. For a fresh
  plan, comment again after a result appears (#172).
- **Check alerts on `ferry_webhook_rejected_total`.** Watch for `access_unavailable` and
  `intake_failed` on GitLab, and `stopping` and `standby` on either service (#173, #176).

### Fixed

- **Give ferry time to finish a running plan or apply on shutdown.** Set the stop grace
  period to your longest job in `/jobs` plus a minute. The defaults (Docker 10 seconds,
  Kubernetes 30, Nomad 5) can still cut an apply short. Stop the executor last: use a
  Kubernetes sidecar (it shares the pod’s 30-second default, not another 30 seconds).
  See [Stopping the service](docs/serve.md#stopping-the-service)
  for your runtime (#176).
- **Queued jobs don't start during shutdown.** Ferry tells waiting callers to retry,
  refuses new webhooks with 503 and keeps renewing existing `ferry run` leases. Nothing
  is replayed on restart. Comment again when ferry is back (#176).

## [0.17.5] - 2026-12-22

### Changed

- Higher dependency floors: `opentelemetry-exporter-otlp-proto-http>=1.46.2` (#166), `PyYAML>=6.0.5`
  (#167) and `opentelemetry-sdk>=1.46.2` (#168).

### Fixed

- The image includes `hvac` (new `vault` extra), so playbooks run with
  `FERRY_OPENBAO_PLAYBOOK_TOKEN=1` can use `community.hashi_vault` lookups. The build checks that it
  imports (#169).

## [0.17.4] - 2026-12-19

### Fixed

- Live run view (#156): the "So far" line now counts ok and skipped results as they come (it only
  refreshed when a host's state changed; seen on the first production run).

## [0.17.3] - 2026-12-19

### Fixed

- Live run view (#156): a row you opened on a page too short to scroll no longer moves when the run
  seals (the reading position was only held once the page was scrolled). "No estimate" says
  "earlier applies", not "applys".

## [0.17.2] - 2026-12-19

### Fixed

- Run pages on a phone (#156): the run details' full sha256 made the page scroll sideways; it wraps
  now, and the roll-up's tables scroll inside themselves instead of widening the page.

## [0.17.1] - 2026-12-19

### Fixed

- Live run view (#156): in a job over several inventories, only the first inventory's run was linked
  from a comment; its result replaced the "running" comment before the next inventory started. Each
  later inventory's run now posts its own "running · Live:" comment, which its result replaces. The
  Live line names the inventory whenever the job covers more than one.

## [0.17.0] - 2026-12-19

### Added

- Live run view (#156): `/runs/<id>` shows a plan or apply while it happens and becomes its audit
  record when it ends, at the same URL. The run gets its id as ansible starts; the change's "running"
  comment links the page (and says "usually N min" when ferry has run the same thing three times),
  and is edited once more on the first failure. The page has a pinned bar (state, task N of M, hosts
  answered, the host a task waits on, an estimate from the last five runs of the same action,
  inventory and scope, what needs attention), a class board (every host as a chip in a class of 12
  or fewer, counts plus the hosts that need a look in larger ones), Unexpected first, and one
  collapsed row per distinct change with its coverage counting up. It never moves what you are
  reading; "N new changes", Follow and Hold updates. When the record is stored the page seals in
  place: verdict, duration and sha256 appear, nothing reloads. `GET /runs/<id>/events` is a
  server-sent event stream from one producer per run, logged append-only (`Last-Event-ID` resumes
  with nothing lost), fanned out in memory, redacted exactly as the record, with a heartbeat every
  15 s. New settings `FERRY_LIVE_MAX_PER_RUN` (100) and `FERRY_LIVE_MAX_VIEWERS` (400). See
  docs/audit.md "While the run happens".
- ferry's events callback adds the play's host names to its `play` event.
- The executor forwards ferry_events lines as ansible writes them when the service asks (`"live"`).

### Changed

- Audit pages: a pinned bar (verdict, duration, sha256), the class board, Unexpected items open and
  changes collapsed with "Expand all", the header under "Run details". The record and its sha256 are
  unchanged. The Content-Security-Policy now allows scripts and connections from ferry itself
  (`/runs/live.js`); still no inline script and no external loads.

### Fixed

- Catch-up (#158): a catch-up's roll-up no longer lists its own changes as Unexpected; it expects
  the original run's change set and says "Expected (catch-up of <run>)".
- Catch-up (#159): no second catch-up job is queued for an inventory while one is running.

## [0.16.0] - 2026-12-19

### Added

- Deferred hosts (#154): a guard sets one host fact (`guard.defer_fact`, default `ferry_defer`:
  `{"reasons": ["…"], "until": "<UTC ISO-8601>"}`) and then fails, and ferry treats the host as
  **deferred**, not failed or blocked. The plan stays clean and lists every reason and the ETA; the
  signed plan marker records the deferred hosts and an apply limit without them; apply skips them and
  says so; an apply where every planned host is deferred is refused. `until` is normalised to UTC;
  a malformed fact is not a defer (the failure counts as before), and the busy marker still works, so
  a guard can serve old and new ferry. See docs/concepts.md "Deferred hosts".
- Catch-up (#154): `ferry serve` tracks the hosts an apply skipped. Once the change merges, it plans
  the default branch on just those hosts and applies the ones that plan clean and aren't deferred,
  at their ETA or every `FERRY_CATCHUP_INTERVAL_MINUTES` (15), and only while the default branch is a
  commit ferry applied cleanly to that inventory; otherwise they're recorded as superseded for the
  next change. Each outcome is appended to the skipping apply's audit page ("Catch-up of deferred
  hosts") and, when it needs a person, noted on the change. New metrics:
  `ferry_deferred_hosts_pending`, `ferry_deferred_hosts_overdue` (pending longer than
  `FERRY_CATCHUP_OVERDUE_HOURS`, 24) and `ferry_catchups_total{outcome}`.

### Fixed

- A plan refused before it ran (policy check, bad limit, …) no longer keeps the inventory lock the
  service took for it; a lock the change already held stays.

### Changed

- Docs: upgrades go to a separate development instance first (own config repo, identity, state and
  host), proven with a plan and an apply there, then to production (docs/operations.md "Upgrade",
  lode/practices.md "Releasing").

## [0.15.0] - 2026-12-18

### Added

- Audit pages (#152): with `FERRY_AUDIT_DB` + `FERRY_AUDIT_URL`, `ferry serve` stores every plan and
  apply as an immutable record and serves it at `/runs/<id>`, linked from the comment
  ("🔒 Audit: …"). The page has the header (repo, change, commit, inventory, limit, who, when,
  result, trace id, ferry version, sha256), the roll-up (the full report), then the full output:
  every task result of every host with its whole diff, the raw events and the raw ansible-playbook
  output (also as plain-text downloads). `/runs?repo=&pr=` lists a change's runs. Records are
  insert-only (SQLite triggers refuse UPDATE/DELETE), hashed (sha256 of the canonical JSON, served
  as `record.json`), sealed with a key derived from the webhook secret, and pinned by the comment's
  signed marker (`audit: {id, sha256}`). Access goes through a forward-auth proxy header
  (`FERRY_AUDIT_AUTH`, `_USER_HEADER`, `_GROUPS_HEADER`, `_GROUPS`), optionally on its own listener
  (`FERRY_AUDIT_PORT`). See docs/audit.md (#152).
- Runners keep the whole ansible-playbook output and every callback event of a run (for the record).

## [0.14.3] - 2026-12-18

### Fixed

- A plan whose scope is plain patterns (a role's play group, host_vars, group_vars) that match no host
  in an inventory is a no-op there ("no hosts (macos_build match no host in this inventory)"), not a
  failed plan: ansible-playbook's "leaves us with no hosts to target" before any host ran is read as
  nothing to plan. The plan takes no lock, and apply says nothing to apply. Any other early failure
  is still a failed plan (#151).

## [0.14.2] - 2026-12-18

### Fixed

- A change whose ferry.yaml differs from the default branch's only in display settings (`report`)
  no longer plans every host: under `ferry serve`, ferry.yaml then counts as ignored for scope
  ("only display settings (report) changed"), so a docs-and-report change is a no-op plan (#150).
  Any other difference, or a ferry.yaml that doesn't load, still plans everything. The CI driver
  reads ferry.yaml from the change itself and keeps the old behaviour.

## [0.14.1] - 2026-12-18

### Fixed

- The report shows task names without the `role : ` prefix Ansible adds to a role's tasks, so a change
  reads `sshd: Hardening drop-in`, not `sshd: sshd : Hardening drop-in` (#149).
- The GitLab upload of the full report no longer repeats its verdict above the title.

## [0.14.0] - 2026-12-18

No marker, API or state DB changes. `report:` is not part of the config digest: plans made before the
upgrade stay valid.

### Added

- **Change-first plan and apply report** (#146, #147). Comments are organized by change, not by host: the
  verdict, then **Unexpected** first (failed/unreachable/blocked hosts, changes outside the expected
  classes, changes from roles the PR didn't touch, hosts whose diff differs from their class peers,
  hosts missing a change their peers get), or one line "Only what you expected: …". Then each change
  once, with its coverage per machine class (`compute 40/40 · storage 11/12`), hosts with the same diff
  sharing it, and cohorts of hosts with identical plans. A real 59 KB plan with 11 results left out
  now fits in under 10 KB with none left out.
- `report:` in ferry.yaml: `classes` (inventory groups that are machine classes, first match wins),
  `comment_chars` (default 10000), `publish` (default true).
- A `ferry-expect: classes=… roles=… hosts=… groups=…` line in the PR/MR description sets what the
  change is expected to touch, instead of what ferry derives from the changed files.
- The full report (every task result of every host) is published next to the comment and linked: a
  GitHub check run (the App needs **Checks: write**) or a GitLab project upload. If publishing fails,
  the comment says so and keeps the details.

### Changed

- Diffs name the file a task manages instead of Ansible's temporary copy of a template (the
  `ferry_events` callback records the task's `dest`/`path` and the host's inventory groups).
- The "why" list under Scope counts ignored files instead of listing them; changes without a diff
  always show their task name.

## [0.13.0] - 2026-12-17

Service API 6 (was 5). No ferry.yaml, marker or state DB changes. With no new setting, behaviour is
unchanged (ed25519); rolling back to 0.12.1 is safe while `FERRY_OPENBAO_SSH_KEY_TYPES` is unset.

### Added

- **SSH key types are configuration** (#144). `FERRY_OPENBAO_SSH_KEY_TYPES` lists the types the SSH
  CA's role signs, preferred first: `ed25519` (default), `ecdsa-p256`, `ecdsa-p384`, `ecdsa-p521`.
  Service jobs generate the first; the run API accepts any listed type and names the accepted ones
  when it refuses a key; `GET /api/version` advertises the list (`run.ssh_key_types`,
  `ssh_key_types`) and `ferry run` generates the first type it knows (ed25519 against an older
  service). Listing two types lets a CA migrate without an outage (docs/serve.md, "SSH key types").
- Every key type is described once, in `ferry/sshkeys.py`; public keys and certificates are checked
  from the OpenSSH wire format, so a future (e.g. post-quantum) type is one registry entry.
- **Release assets** (#143). Publishing a GitHub Release runs `release-assets`, which builds the
  wheel and sdist from the tag and attaches them with `SHA256SUMS`. Install the wheel from the
  release URL pinned by its sha256 (`pip install --no-deps --require-hashes`), not from PyPI.

### Changed

- `redact.sensitive_paths` defaults include every registered key file (`*/id_ecdsa*` is new). This
  changes the config digest, so plans made before the upgrade must be re-planned before apply.
- The run API's public key size limit is 16 KiB (was 1 KiB), with room for post-quantum keys.

## [0.12.1] - 2026-12-11

Traces cover the whole job. The service API stays at 5. No config, env, API, marker or state DB changes;
rolling back to 0.12.0 is safe.

### Fixed

- **Traces cover the whole job** (#134). A first real trace had an 80-second hole: installing the
  checkout's collections. New spans: `ferry.collections`, `ferry.ack`, `ferry.change_lookup`,
  `ferry.changed_files`, `ferry.reach` and `ferry.apply_checks` (#141). A plan that reaches no host now
  carries the trace id footer too.

## [0.12.0] - 2026-12-11

OpenTelemetry traces for `ferry serve`: one trace per job, from the webhook to the comment, with a span
per Ansible play and task. Off unless an OTLP endpoint is configured. The service API stays at 5.

**Upgrading:**
- New optional extra `ferry[tracing]` (the container image has it). New env: the standard `OTEL_*`
  variables; nothing changes until `OTEL_EXPORTER_OTLP_ENDPOINT` (or `..._TRACES_ENDPOINT`) is set.
- The state DB gains a `trace_id` column in `jobs` (added at startup; older versions ignore it). Rolling
  back to 0.11.1 is safe.
- `ferry_events` lines carry `t` and the file has `play`/`task` start lines; older readers skip them.
  Markers and plan digests are unchanged: no re-plan needed.

### Added

- **Job traces** (#134, #138). Root span `ferry.job` (action, repository, change, head commit, inventory,
  trigger, result) with children for intake, queue wait, checkout, scope, limit, lock, credentials
  (role, mount and TTL only), `ansible.run`, result parsing, comments and commit statuses. Plays and
  tasks become `ansible.play <name>` / `ansible.task <name>` spans with host and changed/failed counts,
  built from the events file, so the executor needs nothing new. `TRACEPARENT` is set for
  `ansible-playbook`, over the executor socket too. The trace id is in `/jobs` (`trace_id`) and at the
  foot of plan and apply comments. Exceptions are recorded by type only; secret-shaped attribute names
  are dropped. See [docs/operations.md](docs/operations.md#traces).

## [0.11.1] - 2026-12-05

A fix for `apply.auto_rebase` on GitLab. The service API stays at 5. No config, env, API, marker or state
DB changes; service and CLI in either order; rolling back to 0.11.0 is safe.

### Fixed

- **`apply.auto_rebase` waits for the new head** (#129). GitLab clears `rebase_in_progress` before the
  MR's `sha` catches up with the rebased branch, so 0.11.0 took a successful rebase for a failed one: the
  job then failed its checkout ("the PR moved on") instead of posting the rebase comment (the push still
  re-planned). ferry now waits up to 90 s for the head to move, and counts a `merge_error` only if it is new.

## [0.11.0] - 2026-12-04

Three opt-in `apply` switches that take people out of steps where they add nothing on GitLab: an
unchanged plan passes its apply status, a change behind its base is rebased by GitLab, and an approval
survives a rebase that leaves the diff alone. The service API stays at 5.

**Upgrading:**
- New `apply` keys (`auto_pass_unchanged`, `auto_rebase`, `keep_approval_on_same_diff`), all `false` by
  default: nothing changes until `ferry.yaml` turns one on. The config digest covers parsed defaults, so
  plans made before the upgrade are refused at apply: re-plan.
- No env, API or state DB changes. Markers may carry `behind`. Rolling back to 0.10.3 is safe once the
  switches are off again (0.10.3 refuses unknown `apply` keys in `ferry.yaml`).
- `auto_rebase` needs ferry's token to be able to push to the source branch (Developer on an unprotected
  branch): GitLab's rebase runs as that user.

### Added

- **Fewer human round trips on GitLab**, three `apply` switches in `ferry.yaml`, all off by default
  (#127). See docs/concepts.md "Fewer round trips".
  - `apply.auto_pass_unchanged` (also per inventory): a clean, whole-change plan of the current head
    that reached hosts and changed nothing sets `ferry/apply: <inventory>` to success ("no changes,
    nothing to apply (auto)") and a bare apply skips it. Not for plans with `--limit`/`--tags`/
    `--skip-tags`, failed or unreachable hosts, a head behind its base, or a head that moved on.
  - `apply.auto_rebase`: a change behind its base is rebased with GitLab's rebase API (never a
    force-push) instead of planned stale or refused; one comment, and the push plans the new head.
    A conflict falls back to the usual refusal.
  - `apply.keep_approval_on_same_diff`: an approval survives a rebase that leaves the diff unchanged
    (GitLab's patch-id and a verbatim per-file fingerprint both match); any diff change needs a fresh one.
  - Metric `ferry_rebases_total`. Plan markers record `behind` when the head was behind its base.

## [0.10.3] - 2026-12-03

A change that reaches no host in an inventory no longer holds that inventory's lock under `ferry serve`.
The service API stays at 5.

**Upgrading:**
- No config, env, API, marker or state DB changes. Service and CLI in either order. Rolling back to 0.10.2
  is safe (a no-host plan holds the lock again until its change merges or closes).
- A lock an open change took under 0.10.2 for a no-host plan stays until that change is planned again,
  merges or closes (or `/ferry unlock`).
- Back up the state DB and don't restart while a job runs, as usual.

### Fixed

- **A no-host plan no longer holds the inventory lock under `ferry serve`** (#123). serve took every
  inventory's lock before scoping, so a change that reached no host in an inventory (`fleet` on a
  base-role change since 0.10.2) held it until it merged or closed, and other changes' plans there
  were refused "locked by". serve now takes the lock before credentials only for an inventory the plan
  reaches; it resolves play patterns (#120) first, without credentials, and the plan reuses that
  resolution. A no-host plan takes no lock, isn't refused by another change's lock, and gives back a
  lock its change held. A plan that reaches hosts locks as before, and apply still needs a current plan.

## [0.10.2] - 2026-12-03

Change scoping honours host-pattern exclusions, so an inventory a change can't reach no longer needs
an apply. The service API stays at 5.

**Upgrading:**
- No config, env, API or state DB changes. Service and CLI in either order.
- Plan markers gain `resolved_empty` and `narrow` on a plan whose play patterns matched no host. Rolling
  back to 0.10.1 is safe: 0.10.1 still skips such an inventory on a bare apply, and refuses a named apply
  of it ("scope differs"), so re-plan after a rollback.
- An open change planned by 0.10.1 keeps its old plan until it is planned again.
- Back up the state DB and don't restart while a job runs, as usual.

### Fixed

- **Change scoping honours host-pattern exclusions** (#120). A role used by a play on
  `all:!puppet_era` planned every inventory as "all hosts", so an inventory whose hosts are all
  `puppet_era` needed an apply (and its approver) for nothing. The plan now resolves such play
  patterns with Ansible against its inventory; when they match no host, the plan says "no hosts",
  takes no lock and the apply status is `nothing to apply`. A change that reaches any host there is
  planned exactly as before.

## [0.10.1] - 2026-12-02

Fixes commit statuses that a refused apply left running on GitLab, which held the MR pipeline and
merge-when-pipeline-succeeds, and stops an inventory whose plan matched no hosts from blocking
anything. The service API stays at 5.

**Upgrading:**
- No config, env, API, plan marker or state DB changes; service and CLI in either order, and
  rolling back to 0.10.0 is safe. Only the service changes behaviour (statuses, bare-apply skip).
- Statuses an older ferry left `running` stay so until the next plan or apply of that head sets them
  again; an open change planned by 0.10.0 gets `nothing to apply` for a no-host inventory on its next
  plan (a bare apply already skips it).
- Back up the state DB and don't restart while a job runs, as usual.

### Fixed

- **A refused or unrun apply no longer leaves its commit status pending or running** (#117, #118). GitLab
  refuses running -> pending, so a refused `/ferry apply` left `ferry/apply: <inventory>` running,
  which held the MR pipeline and merge-when-pipeline-succeeds. A refusal now fails the status with
  the comment's reason (`refused: ...`); inventories a bare apply didn't reach are `not run`
  (`canceled` on GitLab, `failure` on GitHub).
- **An inventory whose plan matched no hosts no longer blocks anything** (#117): its apply status is
  `success: nothing to apply` at plan time, and a bare apply skips it instead of checking (and
  refusing) its apply rules. Only a plan of the applied head and current `ferry.yaml` is skipped.

## [0.10.0] - 2026-12-01

Explicit plan commands can select Ansible tasks with `--tags` / `--skip-tags`, and apply runs
exactly the plan's selection. The service API stays at 5.

**Upgrading:**
- No config, env, API or state DB changes, and existing plans stay valid (no re-plan). Service and
  CLI can be upgraded in either order; a 0.9.0 CLI keeps working against a 0.10.0 service.
- **Upgrade every applier together.** The selection lives in the plan record, and only 0.10.0
  reads it: a 0.9.0 service or GitLab CI driver applying a plan made with `--tags` would run the
  whole playbook. Pin the CI driver to 0.10.0 when the service moves, and before rolling back to
  0.9.0, make sure no open change's latest plan uses task selection (or re-plan it without).
- Back up the state DB and don't restart while a job runs, as usual.

### Added

- **Plan and apply only selected tasks** (#114): `/ferry plan --tags LIST --skip-tags LIST` records the
  exact Ansible task selection; `/ferry apply` accepts neither option and uses the plan's lists.
  Both result comments disclose partial selection, and job history records it. GitLab CI supports
  the same plan flags and `FERRY_TAGS` / `FERRY_SKIP_TAGS`. Autoplan and drift still run the whole
  playbook. No configuration, API, state migration or re-plan is required for existing plans.

## [0.9.0] - 2026-12-01

The service can read its own startup secrets from OpenBao KV, and SSH host pins can live in the
config repository instead of a scheduler-mounted `known_hosts`. The service API goes from 4 to 5.

**Upgrading:**
- **Service before CLI, strictly.** A 0.9.0 CLI requires API 5 (`run.known_hosts`) for *every*
  `ferry run`, not only new flags: against a 0.8.0 service it refuses before requesting any
  credentials. An older CLI keeps working against a 0.9.0 service but does not enforce
  repository pins.
- **Re-plan open changes after upgrading the service.** The config schema gains an `ssh`
  section, which changes the config digest recorded in plans, so applying a plan made before
  the upgrade is refused as stale. Plan again (`/ferry plan`) and apply the new plan.
- No config or env changes are required, and no state DB migration. With `ssh.known_hosts`
  unset and the existing `_FILE`/inline secret sources, SSH and startup behave as in 0.8.0.
- Adopting either feature is optional and separate: see docs/serve.md ("Direct startup from
  OpenBao") and docs/configuration.md#ssh.

### Added

- **Load service secrets directly from OpenBao** (#111): exclusive `_OPENBAO` sources for App key, webhook secret and GitLab token. Restart to rotate; no API contract change.
- **SSH host pins can live in the config repository** (#112): `ssh.known_hosts` selects a default-branch file for service/executor jobs and `ferry run`, including host CA entries. No scheduler mount or `/etc/ssh` write is needed; unset preserves current SSH behavior. The new config schema changes plan digests: re-plan existing changes.

### Changed

- **Breaking:** **Upgrade the service before the operator CLI** (#112): API 5 `run.known_hosts` returns trusted host pins (or null); every new CLI run requires this capability so older services cannot silently omit configured pins. Configured pins conflict with the lab `--no-host-key-checking` flag.

## [0.8.0] - 2026-12-01

Operator runs (`ferry run`) can skip tagged tasks, and `--limit` is checked and resolved before any
credentials are issued. The service API goes from 2 to 4 (API 3 was never released on its own).
**Upgrading:** upgrade the service first. An older CLI keeps working against it, but a 0.8.0 CLI
refuses `ferry run --limit` or `--skip-tags` against a service below API 4 (it asks you to upgrade
the service or drop the flag), before requesting any credentials. On start the service adds two
columns (`skip_tags`, `limit_host_count`) to the SQLite `jobs` table; back up the state DB first.
Webhook plans/applies and existing plans are unchanged.

### Added
- **Skip selected operator tasks with `ferry run --skip-tags`** (#109): a validated,
  audited comma-separated list, usable alongside `--tags` with check/diff or apply. Upgrade
  the service before using the flag: it requires `run.skip_tags` (API 3) and an exact response
  echo. Skip lists record intent, not certificate restrictions.

### Security
- **Operator limits fail closed before credentials** (#108): `ferry run --limit` shares plan
  character checks and resolves the pinned local inventory before requesting a certificate.
  Empty matches refuse. Upgrade the service alongside the CLI for `run.limit_checked` (API 4).
  Resolved hosts are client-asserted audit intent, not certificate restrictions.

## [0.7.0] - 2026-12-01

A host that is down on purpose no longer blocks every change: `/ferry plan --limit 'all:!HOST'`
plans without it, and `/ferry apply` applies exactly that plan. **Upgrading:** nothing to change.
Existing plans stay valid, and the service's API is unchanged (still API 2).

### Added
- **`/ferry plan --limit PATTERN`** (#102, #103): plan a change without a host that is down on purpose,
  for example `/ferry plan --limit 'all:!printer-2'`, instead of commenting it out of the inventory.
  Ansible resolves the pattern against the change's inventory; one that matches no host is refused.
  The plan comment shows the limit and lists the hosts it left out as `⏭️ excluded (limit)`, and
  clean-ness counts only the planned hosts. `/ferry apply` takes no `--limit`: it applies with
  exactly the plan's, and is refused with a note if you give one. A push drops back to every host,
  and drift ignores limits. The CI driver takes `ferry plan --limit` (or `FERRY_LIMIT`). Nothing to
  change on upgrade: existing plans stay valid.

## [0.6.0] - 2026-11-30

ferry can now run operator jobs before a GitHub App exists (`FERRY_MODE=run-only`), run a
subset of a playbook (`ferry run --tags`), and the CLI and service negotiate an API contract
before anything runs. **Upgrading:** upgrade the service before (or with) the CLI. A 0.6.0 CLI
talks to a 0.5.x service for plain runs (it reads the missing `/api/version` as API 1), but
refuses `--tags` until the service advertises `run.tags`. The service now rejects unknown
request fields with 400, so an older CLI sending only known fields is unaffected.

### Added

- **Run a subset of a playbook** (#97): `ferry run --tags LIST` forwards a validated comma-separated tag list to Ansible and records the exact selection in the run audit and `/jobs`. Existing runs need no changes; omit the flag to keep running all tasks.
- **Run the CLI service before a GitHub App exists** (#98): explicitly set `FERRY_MODE=run-only` with a read-only repository token file, trusted default branch, operator identity allowlists and OpenBao settings. This mode has no `/webhook` route, worker or drift scheduler; all operator run gates still apply. Existing webhook deployments are unchanged; see the run-only setup in `docs/serve.md`.
- **Discover service compatibility before operator execution** (#99): `GET /api/version`
  and `Ferry-API: 2` identify the service contract; `ferry version` shows both sides. Operator runs
  now require reachable contract discovery (legacy 404 means API 1); optional features fail closed
  before git or credentials. Unknown API request fields return 400. See [API compatibility](docs/api.md).
- **Require service support for operator tags** (#99): `--tags` requires advertised
  feature `run.tags` before git, credentials or Ansible; the start-response echo remains a
  second safeguard. Upgrade the service before using the flag.
- **Discover run-only service mode** (#99): API 2 advertises `serve.run_only` only
  with `FERRY_MODE=run-only`; webhook mode continues to advertise only `run.tags`.

## [0.5.0] - 2026-11-25

ferry now answers on the change as soon as it queues a job, and keeps it to one comment per job: the
ack it posts at once is edited to `running` and then replaced with the result. The hidden plan
record is still the last line of a comment by ferry's own account, and the apply gates read it the
same way. **Upgrading:** nothing to change. `ferry.yaml` parsing didn't change, so plans made by
0.4.x stay valid. Jobs queued when the old version stops are lost as before, and the new version
doesn't know about them; re-comment those.

### Added
- **ferry answers at once, in one comment per job** (#89): when `ferry serve` queues a plan, an
  apply or a `/ferry unlock`, it posts `⏳ ferry plan: <inventory> @ <commit> queued (job N)` within
  a second or two, edits it to `running` when the job starts, and then replaces it with the result
  or the refusal. A busy change no longer collects a comment per step. The comment that asked gets
  an 👀 reaction (GitHub) or award emoji (GitLab). If the ack can't be edited, the result is a new
  comment, as before. See [docs/serve.md](docs/serve.md#progress-on-the-change). No new
  permission: ferry edits its own comments with the access it already uses to post them.
- **`queued` and `running` commit statuses** (#89): with `FERRY_COMMIT_STATUS=1`,
  `ferry/plan: <inventory>` and `ferry/apply: <inventory>` go to pending `queued` and then
  `running` at the same moments as the ack. A plan or apply that stops before an inventory now
  resolves that inventory's status (`not run`, or `not applied`) instead of leaving it as it was.
- **Jobs a restart left behind are reported** (#89): at startup, the service edits the ack of every
  job the last run left queued or running to say it didn't finish, and records it as `error` in
  `GET /jobs`. Re-run the command. `/jobs` still lists finished jobs only.
- **Homebrew install for the CLI** (#86): `brew install jfryman/tap/ferry` on macOS or Linux,
  from [jfryman/homebrew-tap](https://github.com/jfryman/homebrew-tap). The formula installs the
  `ferry` CLI for `ferry run`. It doesn't install Ansible or the `service` extra, so install the
  `ansible-core` version your repository pins yourself. The tap follows new releases
  automatically. Without Homebrew, `pipx install 'git+https://github.com/jfryman/ferry@vX.Y.Z'`
  works too; see [docs/run.md](docs/run.md#install). Nothing changes for existing installs.
- **A proposed design for an audit trail, and its API contract** (#88), for review:
  [docs/rfcs/0001-audit-trail.md](docs/rfcs/0001-audit-trail.md) and
  [docs/api/audit.openapi.yaml](docs/api/audit.openapi.yaml). It covers a hash-chained event
  log kept apart from the lock store, applies linked to exactly one plan, a plan-versus-apply
  verdict, change-request references, and an authenticated `/api/v1` read API with
  `ferry audit show|export|verify`. Documentation only: nothing changes in ferry, and there is
  nothing to do.

### Changed
- **Commit status descriptions** (#89): the pending description while a job runs is `running`,
  not `planning` or `applying`. If something matches on the old text, update it.

## [0.4.2] - 2026-11-24

### Security
- **cryptography floor raised to 50.0.2** (#80). The old floor (`>=42`) allowed versions with
  published advisories, including a vulnerable OpenSSL bundled in wheels below 48.0.1
  (GHSA-537c-gmf6-5ccf) and fixes in 49.0.0 and 50.0.0. ferry uses cryptography for RS256 identity
  token checks and OpenSSH key parsing; the other advisories (PKCS#7 decryption, X.509 path
  building) are in code ferry doesn't call. **Who is affected:** pip or wheel installs of the
  `service` or `test` extras into an environment that already had an older cryptography, for
  example a CI image or an operator's virtualenv. The published container images already shipped
  50.0.2. **What to do:** upgrade to 0.4.2, or pin `cryptography>=50.0.2`.

### Changed
- **Higher dependency floors** (#80): `PyYAML>=6.0.4`, `pytest>=9.2.0` (the `test` extra) and
  `setuptools>=84.2.1` to build. If you pin older versions, raise those pins. The test suite passes
  against exactly these versions. Supersedes Dependabot #75–#78.
- **Contributor guide: how to write changelog entries** (#79), in `AGENTS.md`. No behaviour change.
- **Dependabot also watches GitHub Actions and the Docker base images** (#80), as well as pip. No
  behaviour change.

## [0.4.1] - 2026-11-24

### Added
- **A separate signing role for CLI certificates** (#69): `FERRY_RUN_SSH_ROLE` and
  `FERRY_RUN_SSH_PRINCIPAL` (default: the service's own). A service role pinned to the service's
  network refuses CLI certificates used from operator machines; a second role carries the operator
  networks (office LAN, VPN, tailnet) as OpenBao configuration. See `docs/run.md`.

### Changed
- **Shorter README, topic docs under `docs/`** (#66): configuration, `ferry serve`, `ferry run`,
  security and operations each have a page, plus `AGENTS.md` for contributors. No behaviour change.
- **`SECURITY.md`** (#72, part of #71): how to report a vulnerability privately, supported versions
  and the 0.1.x approval advisory. The Nomad example now uses v0.4.0.

### Fixed
- `ferry run` shows the service's refusal reason, for example `service refused request (HTTP 409):
  inventory locked` (#67). Only a short JSON `error` from the service is shown, with control
  characters removed; any other body (a proxy's page) still shows only the status.
- A failed `ssh-keygen` (for example a uid with no passwd entry in a container) is a clean
  `ferry run` error, not a traceback (#68).

## [0.4.0] - 2026-11-24

`ferry run`: operators run Ansible from their own machine, **through the running service**. The
service owns the inventory lock, mints the per-run credentials and records the audit, as it does for
webhook jobs (#50, #52). It's a break-glass path: no PR, review or approval. The API is off unless
`FERRY_RUN_OIDC_ISSUER` and `FERRY_RUN_OIDC_AUDIENCE` are both set.

### Added
- **`ferry run [-i inventory] [--limit …] [--apply] [--reason …] playbook`** (#52): check/diff by
  default, `--apply` to write. The CLI gets an OpenBao identity token from `--token-command` and
  sends it as a bearer token to `POST /api/runs`, then `/api/runs/<id>/lease` and `/finish`. It
  generates a throwaway ed25519 key, keeps credentials in a private temporary directory, renews
  its lease while Ansible runs, and stops Ansible if the lease can't be renewed.
- **Authorization:** RS256 identity tokens verified against the issuer's JWKS, with a fixed issuer
  and audience. The caller must be on `FERRY_RUN_ALLOWED_SUBJECTS`/`_GROUPS` **and** the inventory's
  `apply.run_allowed` in the default branch's `ferry.yaml`.
- **Locks are shared:** CLI runs, PR jobs and scheduled drift all use the same inventory lock. A CLI run
  blocks a PR plan or apply and the reverse. Leases expire if a client dies, and survive restarts.
- **Audit** (#64): job records (`/jobs`) and a `ferry.runs` log line for every CLI run event:
  issued, ok, failed, expired and refused. Each has the identity subject and display name,
  inventory, SHA, mode, limit, playbook, reason, time, and the certificate serial. Starts
  refused for a verified identity are recorded too. `--reason` is optional (at most 256 characters).
- Lab scenarios for operator check/apply, unmerged apply, denied identity, contention and lease expiry.

### Security
- **Upgrade from 0.1.x:** approvals in 0.1.x weren't head-aware. Any approval counted, even one
  given before a later push, so a change could be applied with commits nobody approved. Head-aware
  approvals landed in 0.2.0 (#5); 0.3.0 also stopped counting approvals from the PR's pushers (#25,
  #43). Anyone still on 0.1.x, including CI pins, should upgrade.
- **An apply must be the default-branch head** (#58): the service refuses (409) a `--apply`
  whose SHA isn't the head it fetched, so operators apply only merged code. Check mode may name any
  published SHA. Empty allow-list entries and empty group claims never match.
- **Short CLI certificates** (#53, #59): the service asks OpenBao for `FERRY_RUN_CERT_TTL`
  (default `15m`) and refuses a certificate that comes back longer. Certificates are still not scoped
  to the locked inventory (#53 stays open for later).
- **`--insecure-http` no longer disables SSH host-key checking** (#54, #60); that's the separate
  `--no-host-key-checking`, lab only.
- **JWKS cache** (#55, #63): keys are cached for 5 minutes; an unknown `kid` refetches at most every
  30 s; bad tokens never trigger a fetch. If the issuer is unreachable, keys up to an hour old are
  still used, then requests fail closed.
- **No operator identity in code-host comments** (#57, #64): a PR blocked by a CLI run sees
  `run:<id>` only.
- The apply switch stops new CLI runs in both modes, and is re-checked right before signing and
  before credentials are returned. No identity token, OpenBao token, key, vault password or output is
  stored. All supplied credentials are masked in CLI output regardless of length; output over 1 MiB
  is withheld rather than truncated.

### Changed
- **Scheduled drift takes the inventory lock** before minting credentials, and skips (and records)
  inventories that are held. After a restart, stale drift locks are released only once the executor
  confirms it's idle.
- Job records have new columns (`trigger`, `run_id`, `subject`, `display_name`, `mode`, `limit`,
  `playbook`, `certificate_serial`, `counts`, `reason`). Existing state databases are migrated in
  place on start.
- Metrics: new `ferry_jobs_by_trigger_total{action,result,trigger}` (`webhook`, `schedule`, `cli`);
  existing series are unchanged.
- Local lab: the executor socket is on a named volume (Docker Desktop on macOS can't chmod a socket on
  a bind mount).

### Upgrading
- Nothing to do if you don't use `ferry run`: the API stays off. To enable it, see
  [docs/run.md](docs/run.md): an OpenBao identity token role, the two `FERRY_RUN_OIDC_*` settings, an
  allow-list, `apply.run_allowed` per inventory, and an ingress route for `POST /api/runs` and its
  lease/finish routes only. Never route `/jobs` or `/metrics` publicly.

## [0.3.0] - 2026-11-24

Security fixes and Atlantis-parity features for `ferry serve`, from the 0.2.1 review (#21–#30,
#37). Both backends (GitHub and GitLab) get every change.

### Security
- **Locks fail closed** (#21, #38): an API error while checking a lock holder (timeout, 5xx, rate
  limit) refuses and keeps the lock instead of giving it away; only a definite 404/410 makes a lock
  stale. Commands on closed or merged PRs are refused at the webhook, and a queued plan for a PR
  that closed runs nothing.
- **Only PRs into the default branch** (#22, #39), or a branch listed in the default branch's
  `ferry.yaml` `base_branches`. A PR can't allow its own base; a PR retargeted after its plan is
  not applied.
- **Apply refuses a PR behind its base** (#23, #40): applying it would revert what merged since.
  The plan warns, and the apply says to rebase or merge the base first.
- **Comment commands dedupe on the comment/note id** (#37, #41): a comment re-sent with a fresh
  delivery id and re-encoded bytes runs at most once.
- **Comments** (#24, #42): the plan marker must be the last line of ferry's own comment and carries
  an HMAC; PR-controlled text is escaped; the error path and the vault password are redacted; the
  size is bounded.
- **Pushers' approvals don't count** (#25, #43): an approval from anyone who pushed or authored
  commits in the PR doesn't meet the approval rule.
- **`ansible-galaxy` runs in the executor** (#26, #44), with a timeout
  (`FERRY_GALAXY_TIMEOUT_SECONDS`) and none of the service's environment. `FERRY_GALAXY=skip`
  never reads `requirements.yml`.

### Added
- **Commit statuses** (#29, #47): with `FERRY_COMMIT_STATUS=1`, `ferry/plan: <inventory>` and
  `ferry/apply: <inventory>` on the head that ran, so branch protection can require an apply before
  merge. Ferry's own required status never blocks its own apply (GitHub rulesets and classic
  protection; GitLab "pipelines must succeed"); the same name posted by anyone else still counts.
- **`/ferry unlock [inventory]`** (#30, #48): write access, queued like any job and recorded in the
  job history. The change's plan no longer applies after it; plan again.
- **`/ferry help`**, and a reply to a `/ferry …` comment that doesn't parse (#30, #48), at most one
  per change per 10 minutes. Other comments are never answered.
- **Switches** (#28, #46): `ferry switch apply|autoplan off --reason …` (files in
  `FERRY_SWITCH_DIR`), `FERRY_ALLOW_COMMANDS=plan` and `FERRY_DISABLE_AUTOPLAN=1` stop applies or
  automatic plans without stopping the service, queued jobs included.
- **`apply.require_inventory`** and per-inventory apply rules (#27, #45). A bare `/ferry apply`
  stops at the first inventory that fails.
- Local lab: the fake GitHub reports commit statuses; `lab.sh security` covers #21–#23, #25, #29
  and #37.

## [0.2.1] - 2026-11-24

Hardening and observability for `ferry serve`, from the 0.2.0 maintainer review (#11–#17). Both
backends (GitHub and GitLab) get every change.

### Security
- **Replays** (#11, #20): a delivery counts as a duplicate if its id *or* a digest of its exact
  body has been seen. The id isn't covered by GitHub's signature. Seen deliveries are kept in the
  state file for 7 days, so this holds across restarts. Events whose own timestamps are older than
  `FERRY_WEBHOOK_MAX_AGE_MINUTES` (default 10) are refused, close events included: a replayed close
  would otherwise free a reopened PR's locks. The timestamps checked are a comment's
  `created_at`/`updated_at` and a PR's `updated_at`.
- **Comments run the commit they were written about** (#12, #32). `/ferry plan|apply` is pinned to
  the head as of the comment, and `--sha <commit>` names it outright. A head that arrived after the
  comment, or one ferry never saw arrive, is refused with a note. A queued job whose PR moved posts
  "not run".
- **Apply gates run before credentials** (#13, #32): a refused apply costs no OpenBao login and no
  certificate.
- **HTTP limits** (#15, #20): a 1 MiB body cap (`FERRY_MAX_BODY_BYTES`), a 15 s socket timeout and
  at most 32 concurrent connections. Chunked bodies and bad lengths are refused.

### Added
- **`GET /metrics`** (#16, #34), in Prometheus format: jobs by action and result, job durations,
  jobs queued, webhook rejects by reason, queue depth, locks held and the build version. Label values come
  only from fixed sets: no users, commits, error text or credentials.
- **`GET /jobs`** (#16, #34): a bounded, read-only job history in the state file
  (`FERRY_JOB_HISTORY`, default 200).
- **The local lab runs under rootless podman** (#17, #35): `deploy/local/podman-docker` (keep-id
  user namespaces), a persistent `podman system service` via `CONTAINER_HOST`, and `lab.sh replay`.

### Fixed
- Closing a PR releases its locks straight from the lock table, with no git fetch and no
  `ferry.yaml`. An unreachable code host no longer leaks the lock, and an inventory dropped from
  `ferry.yaml` no longer keeps its lock forever. A PR reopened before the job runs keeps its locks
  (#14, #33).

## [0.2.0] - 2026-11-24

ferry runs as a service: `ferry serve`, an Atlantis-style webhook service for a GitHub App or a
GitLab project that holds its own credentials. The GitLab CI driver is unchanged.

### Added
- **`ferry serve` for GitHub** (#1). The service:
  - verifies and dedupes HMAC-signed webhooks;
  - posts plan and apply comments as the App, with installation tokens refreshed before they expire;
  - supports `/ferry plan|apply [inventory]` and scheduled drift;
  - serves `/webhook` and `/healthz`.
- **`ferry serve` for GitLab** (#5): MR and note hooks, `X-Gitlab-Token`, approvals that count only after the current head arrived, and Developer+ to plan or apply.
- **Service locks in SQLite** (#1): the service's own state file, atomic across processes, with nothing stored in the repo.
- **Workspace** (#1). `ferry.yaml` comes from the default branch, and playbooks from the PR at its exact head SHA. Git credentials go through the environment only. Collections are cached per `requirements.yml`.
- **Per-job OpenBao credentials** (#1). Each job gets a workload-identity login, a throwaway ed25519 key signed by the SSH CA, and the vault password. These sit in a 0700 temp dir that is removed, and the token revoked, in a `finally` block. Each job also gets its own SSH ControlPath, so no job reuses another job's connection.
- **`ferry executor`** (#7). Playbooks run as another user or container that can't read the service's secrets. The service sends each job over a Unix socket. The job's token is revoked before the play, unless `FERRY_OPENBAO_PLAYBOOK_TOKEN=1`. The executor refuses to start if it can read any path in `FERRY_EXECUTOR_MUST_NOT_READ`.
- **GitHub merge rules gate apply** (#8): the review decision, required checks, branch protection and rulesets. Checks from ferry's own App are ignored.
- **Container image** `ghcr.io/jfryman/ferry`, for linux/amd64 and linux/arm64, with SBOM and provenance attestations. It is non-root, and the same image runs `serve` (the default) and `executor`. Also included: an example Nomad job (`deploy/nomad/`) and the local lab (`deploy/local/`), which runs the whole loop in containers.
- **GitHub Actions**: tests on every PR and push to `main`, and the image build and publish.
- `FERRY_JOB_TIMEOUT_MINUTES`, `FERRY_OPENBAO_SSH_TTL`, `FERRY_OPENBAO_SSH_PRINCIPAL`, `FERRY_STARTUP_ATTEMPTS`.

### Security
- Only approvals from users who could apply count, and never ferry's own account. With `apply.allowed_users`, the applier must be listed **and** still have access (#2).
- Write access (Developer+ on GitLab) is checked in the webhook handler, before a job or any credential exists. The job queue is bounded (503 when full). `/healthz` returns no error text (#3, #10).
- Certificates are requested with an explicit TTL and principal. The job's credentials are redacted from output, and failed revokes are logged (#4).
- The plan rule covers pushers as well as authors. A non-writer's push into a writer's PR waits for `/ferry plan` (#10).
- The image checks host keys by default (`ANSIBLE_HOST_KEY_CHECKING=True`). Mount known_hosts at `/etc/ssh/ssh_known_hosts` (#10).

### Changed
- Docs and lab examples use generic names (#9, #10).
- `ferry serve` retries the code host at startup while it's unreachable (#10).

## [0.1.1] - 2026-11-14

### Fixed
- Diffs show the target path, not the controller's temp template.

## [0.1.0] - 2026-11-14

### Added
- The plan/apply/drift engine, the GitLab backend, tag locks, the CLI driver for GitLab CI, and drift metrics as node_exporter textfiles.

[Unreleased]: https://github.com/jfryman/ferry/compare/v0.24.0...HEAD
[0.24.0]: https://github.com/jfryman/ferry/compare/v0.23.0...v0.24.0
[0.23.0]: https://github.com/jfryman/ferry/compare/v0.22.0...v0.23.0
[0.22.0]: https://github.com/jfryman/ferry/compare/v0.21.0...v0.22.0
[0.21.0]: https://github.com/jfryman/ferry/compare/v0.20.0...v0.21.0
[0.20.0]: https://github.com/jfryman/ferry/compare/v0.19.0...v0.20.0
[0.19.0]: https://github.com/jfryman/ferry/compare/v0.18.2...v0.19.0
[0.18.2]: https://github.com/jfryman/ferry/compare/v0.18.1...v0.18.2
[0.18.1]: https://github.com/jfryman/ferry/compare/v0.18.0...v0.18.1
[0.18.0]: https://github.com/jfryman/ferry/compare/v0.17.5...v0.18.0
[0.17.5]: https://github.com/jfryman/ferry/compare/v0.17.4...v0.17.5
[0.17.4]: https://github.com/jfryman/ferry/compare/v0.17.3...v0.17.4
[0.17.3]: https://github.com/jfryman/ferry/compare/v0.17.2...v0.17.3
[0.17.2]: https://github.com/jfryman/ferry/compare/v0.17.1...v0.17.2
[0.17.1]: https://github.com/jfryman/ferry/compare/v0.17.0...v0.17.1
[0.17.0]: https://github.com/jfryman/ferry/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/jfryman/ferry/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/jfryman/ferry/compare/v0.14.3...v0.15.0
[0.14.3]: https://github.com/jfryman/ferry/compare/v0.14.2...v0.14.3
[0.14.2]: https://github.com/jfryman/ferry/compare/v0.14.1...v0.14.2
[0.14.1]: https://github.com/jfryman/ferry/compare/v0.14.0...v0.14.1
[0.14.0]: https://github.com/jfryman/ferry/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/jfryman/ferry/compare/v0.12.1...v0.13.0
[0.12.1]: https://github.com/jfryman/ferry/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/jfryman/ferry/compare/v0.11.1...v0.12.0
[0.11.1]: https://github.com/jfryman/ferry/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/jfryman/ferry/compare/v0.10.3...v0.11.0
[0.10.3]: https://github.com/jfryman/ferry/compare/v0.10.2...v0.10.3
[0.10.2]: https://github.com/jfryman/ferry/compare/v0.10.1...v0.10.2
[0.10.1]: https://github.com/jfryman/ferry/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/jfryman/ferry/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/jfryman/ferry/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/jfryman/ferry/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/jfryman/ferry/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/jfryman/ferry/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/jfryman/ferry/compare/v0.4.2...v0.5.0
[0.4.2]: https://github.com/jfryman/ferry/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/jfryman/ferry/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/jfryman/ferry/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/jfryman/ferry/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/jfryman/ferry/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/jfryman/ferry/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/jfryman/ferry/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/jfryman/ferry/releases/tag/v0.1.0
