# Design decisions

## Extra-variable allowlists (#254)

Only named projects accept `extra_vars`; top-level lists and values supplied to
legacy single-playbook configuration are refused. Named completion already uses
the aggregate project gate and named runs already exclude default-playbook
catch-up. Legacy status, note reads and deferred-host paths are unchanged.
Interrupted jobs retain their selected playbook in stopped comments and job history
after restart, including ordinary jobs without extra variables.
No inheritance expands a sibling project's authorization. Absent and empty lists serialize
as before in the configuration digest. Names exclude controller, connection and
magic variables, private names and the ansible-core 2.20 reserved-name snapshot.
Values are JSON data with a 4096-byte cap and depth limit 20; template markers,
`#jinja2:` headers and `__ansible` object keys are refused recursively instead of
relying on Ansible unsafe string tags. NAME=VALUE is text; JSON is necessary for booleans and numbers.
Extra-variable plans use a `:extra-vars-v1` configuration suffix: 0.23.0 ignores
unknown marker fields but its configuration gate refuses this value. Apply
revalidates the current allowlist and materializes exactly the signed data in a
temporary file. Such applies leave completion owed across heads until a plain
whole-project plan is applied, or qualifies for auto-pass. A plain no-host plan
also clears it, consistently with ordinary completion; an extra-variable no-host
plan never does. Queue comparison and pinned-plan comparison preserve JSON type
distinctions (false is not zero). Only verified names appear in public job
history. Values are saved in state and audit, visible in change comments and
authenticated job/audit pages, and may be printed by playbooks. Hard kills can
leave private temporary files behind; ordinary exits and exceptions remove them.
Service commands only: the legacy CI driver lacks a trusted default-branch
configuration boundary, so it and operator runs reject this option.
## All-host project execution preserves changed-file expectations (#255)

`PlaybookConfig.scope == "all"` widens execution only after `project_reach`. Scope expectation
fields retain the changed roles/hosts/groups. `scope_mode` and a digest of changed-file names are
saved only for opted-in projects, preventing stale no-host resolution from authorizing a changed
scope. Absent project scope is omitted from config digest serialization for compatibility.
`--limit` is rejected before the change checkout and credentials. Any deferred plan host or
narrowing field rejects apply. Apply-time guards may still split a run, so all-host playbooks put
read-only guards for all hosts in an initial linear play with `any_errors_fatal: true`, without
skipping, ignoring or rescuing failures. A first play alone does not stop peers. Conditions may
change later; no rollback/distributed transaction is promised. Required fact setters use `always`.
Named-project catch-up remains disabled.

A task filter leaves out whole hosts without a sign, a tag that matches nothing looks like "nothing to apply", and filters also
come from `ansible.cfg` and the environment. So the proof comes from the run: the callback writes each play's targeted hosts,
their uncapped number and the filter in effect; `RunResult.coverage` joins them (None if any play's list is missing or cut),
and the signed plan and apply markers keep `{filtered, hosts, names}` (`names` is a digest). `_uncovered` closes both gates
for a filtered or unproven plan; the apply's coverage must equal the plan's; `nothing_left_to_apply` wants zero targets, or an unchanged
result from every target. Every decision whether a named project's plan with a run needs an apply goes through that method. Repository filters aren't
overridden: that would run tasks a repository leaves out on purpose. The record is the union of hosts over all plays, so it doesn't show which play a host was in, or what a play did there.
A no-host plan (`noop`) that comes from the inventory has no record from a run: its answer comes from the resolver at plan time and opens the
gate by itself, so resolving again at an apply would close nothing. Ordinary projects do the same.
Ordinary projects keep the older rules and records. See [scope](../docs/concepts.md#all-host-projects) and
[configuration](../docs/configuration.md#named-projects).

## Conservative project reach is separate from legacy scope (#260)

`scope.project_reach` returns a boolean and reasons for the answer without a change number or plan. It
requires a runner and policy checks by its caller. Ansible resolves changed host/group membership
and project play patterns independently; inventory execution stays in the executor boundary.
Existing empty scopes stay empty. Disjoint host/group variables do not reach the project, matching
what today's host-limited run executes. Reads of another host's variables outside the project's
plays remain an existing limitation, not a reason to widen all role-based projects. Unknown
membership and unresolved graphs count as reaching. Recognized static inventory-changing task
keys count as reaching too (short, builtin and legacy names); this is not general runtime
dependency discovery.
`compute` and current planning are unchanged, including signed bytes and config digests.
This is a developer API only: no existing plan, configuration or digest changes. Unknown
inputs count as reaching; inventory parsing stays in the supplied executor-backed runner.
Graph inspection follows project playbooks, used roles/dependencies and static task imports.
Visitation is keyed by file and context: role data subsequently imported as tasks is inspected
again as tasks. Recognized `action`/`local_action` text and mapping forms are included;
`!vault`, `!vault-encrypted` and `!unsafe` are plain data here, other tags remain unknown.

Known gap [#207](https://github.com/jfryman/ferry/issues/207): legacy `_load_yaml` still hides plays
when an inline Ansible tag makes `safe_load` fail. Existing empty-scope trust is unchanged; the
new graph reader does not repair this old behavior. Draft #220 addresses that separate issue.

## Engine first, CI as a thin driver
A CI workflow first and a service later, from the same code. All logic lives in
`Engine`; the CLI only maps CI variables to arguments. A service calls the same methods.

## Own callback plugin instead of parsing stdout
`ferry_events` (aggregate callback) writes JSON lines; the default stdout callback keeps the human
log in the job. Callbacks receive Ansible's censored copy of no_log results; the plugin also drops
diff/msg when a result is censored. Verified by `test_callback_plugin_real_ansible_run_respects_no_log`.

## Plan record = hidden marker in ferry's own MR comment
`<!-- ferry:plan {...} -->` with sha, limit, clean, config digest, time. Apply trusts only markers
authored by ferry's token user (forged markers in human comments are ignored). No plan artifact is
needed: Ansible has no plan file, so apply re-runs live with the same `--limit`; staleness is bounded
by `max_plan_age_hours` (24h) and the head-SHA check.

## Locks as GitLab tags
Need atomic create without new infra. Tag create fails if it exists; tags show the holder in the
UI. Lock taken at plan, held until merge/close (Atlantis semantics); stale holders (closed/merged
MR) are taken over. Consumers must exclude `ferry-lock-*` tags in workflow rules. A service can
swap in a DB-backed LockStore.

## Scope over-approximates
Changed files map to hosts/groups (host_vars, group_vars, roles via play graph + meta deps +
include_role, imported playbooks). Anything unknown, `group_vars/all`, complex host patterns
(`&`, `!`, globs, templates) widen to every host. Docs/CI/tests are ignored.
#120 (2026-12-03): when every "everything" comes from plays and at least one play pattern is
complex, `Scope.narrow` keeps the play patterns (plus plain groups/hosts). The plan resolves each on
its own with Ansible (`limits.resolve_hosts`, resolve_limit.yml, `ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED`
so a broken inventory can't read as empty) before the lock. No host -> noop plan (`resolved_empty`,
`narrow` in the marker), no lock (#123, below), `nothing to apply`. Any host -> unchanged: every host, no limit.
Rejected: a static grammar in ferry (inventories can be plugins/scripts; only Ansible knows), and
joining patterns into one `--limit` (Ansible applies `&`/`!` after every union). Apply compares the
static scope; a `resolved_empty` plan counts as noop only for the same `narrow`. `everything`/`limit`
stay static so apply needs no runner. Narrowing a non-empty result to named hosts is a follow-up.

#123 (2026-12-03): serve's pre-credential lock is taken only for an inventory the plan reaches
(`Engine.reaches_hosts`: static scope; a `narrow` scope is resolved there with a credential-less
runner, and `plan(resolved=...)` reuses it when the patterns still match). Can't tell -> lock (safe
side). A noop plan releases the lock if *its own* change holds it (pre-lock or an earlier plan), never
another's. Invariant kept: a plan that reaches hosts takes the lock in `plan` regardless of serve, and
apply needs a current non-noop plan plus the lock. Rejected: keep the pre-lock and release after the
plan (a no-host plan would still be refused by another change's lock, and block others mid-job).

## Busy marker, not a ferry-specific guard
ferry doesn't know about printers. A task failing with `FERRY_HOST_BUSY: <reason>` marks the host
blocked. The config repo's guard role emits it. Blocked != failed in comments and metrics, but a
plan with a blocked host is not clean (strict: re-plan when the printer is idle).

## Drift via node_exporter textfiles, not Pushgateway
No Pushgateway assumed. Managed hosts usually already run node_exporter, so ferry
writes one textfile per host; staleness of that file is the "drift check didn't run" signal and
needs no extra component. Cost: one write per host per drift run, skipped on blocked hosts.

## Named-project drift preserves project freshness

Named projects run in YAML order under one service inventory lock; `drift: false` alone opts a project out.
CLI drift remains lock-free and requires no code-host credentials. Drift settings do not invalidate plans.
Ansible `--list-hosts` in the runner establishes per-host project membership, not static YAML parsing.
The final report is limited to the union of known project targets (observed results for unknown
discovery), minus blocked/deferred hosts and hosts unreachable in every check. It skips execution
when that set is empty. The report ends any selected alias outside its literal allowlist before
roles or host-side tasks, independently of Ansible pattern splitting. A host no project targets is never contacted for cleanup; an operator must
remove its obsolete file. Busy/deferred hosts are `not_checked`, not failed jobs.
The final report merges one file per host using only complete sets of four unique exact samples for
configured projects. Successful host checks refresh time. Failed tasks retain old time (zero if
none) while changed/failed/info samples are new. Cutoff keeps every sample old. Ended rc-0 targets
without callback results are checked zeros; other missing targets remain unchecked.
It reads old samples on the host, avoiding a second ferry state store and avoiding a fresh sibling
hiding an unchecked project's age. Known targets without a valid old sample set receive timestamp 0 so a
staleness alert can find them. Unknown targets cannot get invented host series: discovery failure
fails the job and preserves only valid old samples. Disabled/removed/non-target series are pruned
only when an enabled project still targets the host and it can next be reported. Blocked/deferred hosts remain untouched across projects.
Healthy results after early play termination or fatal-peer stops retain legacy freshness semantics,
not per-task completion attestation. Each project adds an audit record and job row; the shared
2,000-entry S3 index, 50-record/5 MiB pending spool and 200-row job history fill faster.
The existing per-invocation timeout and independent S3 renewal remain unchanged; credentials must
cover the sum of discovery/check/report runtimes. See [drift](../docs/concepts.md#drift) and
[alerts](../docs/operations.md).

## Alert, don't remediate
Drift raises alerts; auto-apply of main is not implemented (James to decide).

## No third-party deps beyond PyYAML
GitLab API via urllib so the package installs anywhere Ansible does.

## GitHub backend, for an Atlantis-style service
ferry can run as a long-running service (e.g. on Nomad) with a GitHub App (decided 2026-11-23): webhooks
in, clone with the App's installation token at the PR head SHA, comments as the App. In GitHub Actions
a `pull_request` workflow comes from the PR branch, so a PR could take the job's credentials; the
service keeps the credential and its config on the default branch. `GitHubBackend` is token-agnostic
(a string, or a callable returning a fresh installation token); minting the App token (RS256 JWT)
stays in the service so the library keeps its stdlib-only dependencies. Approvals count only the
latest decisive review per user and only for the current head SHA (COMMENTED doesn't undo an
approval; a stale approval doesn't count). `mergeable_state` "unknown" refuses apply rather than
guess.

## Service locks in the service's own file, not the repo
James, 2026-11-23: "Locks shouldn't be tags"; Atlantis keeps them in a local file (BoltDB) and the
service can do the same. `SQLiteLocks`: one row per inventory, primary key + BEGIN IMMEDIATE make
acquire atomic across processes; the file lives on persistent storage (Nomad host volume), one ferry
service per file. Tag locks remain only for the CI-only GitLab driver, which has no storage.

## The service (ferry serve)
James, 2026-11-23: one PR, working as a unit. The service owns the credential and its config:
webhooks are HMAC-verified and deduped by delivery id; jobs run one at a time on a worker thread (the
webhook only decides and enqueues, so GitHub's 10 s timeout is never at risk); ferry.yaml is loaded
from the default branch and passed to the Engine while the playbooks run from the PR checkout at the
exact head SHA (a moved PR is skipped quietly: the newer push brings its own event). The installation
token reaches git only via GIT_CONFIG_* env (http.extraHeader), never .git/config or argv. Plan rule:
auto-plan only for authors with write access; others wait for `/ferry plan` from a writer (a plan is
root-level code execution). Per-job OpenBao credentials (workload-identity login, throwaway SSH key +
CA certificate, vault password) live in a 0700 temp dir that is removed, and the token revoked, in a
finally block. Verified end to end Nov 23: real OpenBao 2.7.2 (JWT login, an SSH signing
role, sshd login with the certificate) and the built image against a fake GitHub API plus a real git
remote (plan, refused apply, apply, unlock).

## Per-job SSH connection sharing
Found in the local lab (2026-11-23): with Ansible's default ControlPath (~/.ansible/cp) a job reused
the previous job's open master connection, so it ran under the previous job's certificate after that
job's credentials were deleted, and sshd attributed it wrongly. credentials.job_credentials now sets
ANSIBLE_SSH_CONTROL_PATH_DIR inside the job's temp dir (and ControlPersist 30s): one certificate login
per job, verified by distinct serials in the target's sshd log.

## Approvals must come from someone who could apply
Found reviewing the service (2026-11-23): `approvers()` returned every user whose latest review
approved the head, and the engine only dropped the author. On a public GitHub repo without branch
protection requiring reviews, anyone can leave an approving review, and a drive-by approval was
enough to apply in the local lab. The engine now counts an approval only if `can_apply()` is true for
that user (write on GitHub, Developer+ on GitLab) and it isn't ferry's own account (a job that got
hold of the service's credentials could otherwise approve). With `apply.allowed_users` set, the
applier must be listed **and** still have access.

## GitHub's own merge rules gate apply too
2026-11-24: ferry's approval check is its own floor, not the repo's rules. A branch could require two
reviews, a CODEOWNERS review or a passing check and ferry would still apply on one approval. Apply
now also asks GitHub (`merge_rule_blockers`, `vcs/github_protection.py`): GraphQL `reviewDecision`,
per-check `isRequired`, and `mergeStateStatus`, with classic protection and active rulesets read to
name the unmet rule and find required checks that never reported. GitHub's verdict is preferred over
re-implementing the rules; the rules are still checked independently because `mergeStateStatus` is
computed for the viewer (an App with bypass sees CLEAN). Checks posted by ferry's own App, or named in
`FERRY_GITHUB_OWN_CHECKS` (service env, never the repo), are ignored so a required ferry check can't
deadlock the apply. Unreadable rules (missing App permission) refuse, naming the permission, and that the
installation has to accept it: in one setup the App had it already and GitHub still said 403. 2026-12-29:
`GET /branches/{b}` says `protected: true` for rulesets alone; its `protection.enabled` is about classic
protection only. Tried on five throwaway branches as owner and with an Actions App token without Administration:
true for classic (reviews only, no rules at all, together with a ruleset), false for a ruleset alone. Only a
plain `false` skips the classic request. REST
`mergeable_state` `blocked` no longer refuses by itself: the new check explains it.

## Permission check before a job exists
Found reviewing the service (2026-11-23): `/ferry apply` from anyone was queued, and the worker did
the checkout, the OpenBao login and the SSH signing before the engine refused it. Now both commands
check `can_apply(commenter)` in the webhook handler, so a refused request costs one API call and no
credential (the engine still re-checks every gate). The queue is bounded (`max_queued_jobs`, 503 when
full), so commenters on a public repo can't pile up unlimited jobs, and `/healthz` (unauthenticated)
no longer returns error text, which can name internal hosts and paths.

## Certificate lifetime, job timeout, redaction of job credentials
Found reviewing the service (2026-11-23). A signed certificate outlives its job: revoking the job's
token doesn't revoke the cert. So the service can ask for an explicit `ttl` and `valid_principals`
(FERRY_OPENBAO_SSH_TTL / _PRINCIPAL) instead of taking the role's defaults, and runs can be killed
after FERRY_JOB_TIMEOUT_MINUTES (the whole process group, so ssh children go too). Keep the timeout
below the cert TTL, otherwise a long apply fails on new connections halfway. The job's OpenBao token
exists only in the per-job env, which the default Redactor (os.environ) never saw: the service now
builds the redactor from os.environ plus the job env, and the runner echoes redacted lines (in the
service the echo goes to the service log, not a CI log). A failed token revoke is logged, not swallowed.
Kubernetes auth needs no code: its login body is the same `{role, jwt}` as the jwt method.

## Playbooks run in `ferry executor`, not in the service (2026-11-24)
A PR's playbooks are untrusted code on the controller. Under the service's uid they could read the
App key or GitLab token, the webhook secret, the workload JWT and the lock DB, and they got the
service's whole environment. Now `ferry serve` with FERRY_EXECUTOR_SOCKET sends each run to
`ferry executor` in a second container (uid 10002) over a Unix socket. That container has no secret
mounts, has the work dir read-only, and gets the job's env plus its credential files' contents.
Chosen over a same-container uid switch, which needs root or CAP_SETUID and leaves the secrets on
the same filesystem, and over a pod/job per run, which needs a pods/create or job-submit grant.
The job's OpenBao token is revoked before any playbook runs (opt back in:
FERRY_OPENBAO_PLAYBOOK_TOKEN). As PID 1 the executor runs kill(-1) after each job and rebinds a
replaced socket, so leftovers can't catch the next job. The playbook still reads the job's cert and
vault password: inherent. The static policy is a lint, not a boundary: a lookup plugin in the repo
runs on the controller during a plan (the lab's `evil` uses one).

## Plans keep the apply credential (the Atlantis model)
2026-11-24. A plan runs the change's code with the same root-capable certificate an apply gets: a
repo lookup plugin or a check-mode task can already run commands as root. The boundary is who can
trigger a plan (the plan rule: writers automatically, anyone else only after a writer's
`/ferry plan`), as in Atlantis: trusted to submit a change, trusted to execute. Rejected: a non-root
plan principal (plans can't see what root sees, so diffs would be wrong) and a root plan inside a
read-only systemd sandbox (D-Bus and secret-read trade-offs, too much to work around).

## ferry's approval check is the floor where the code host has no rules
2026-11-24. On GitLab CE there are no approval rules (the `approval_rules`/`approval_state` APIs
404), so ferry's own check (an approval of the current head by a user who can apply) is the whole
gate there. A GitLab approval-rules integration was written and declined (PR #6): nobody it would
serve runs GitLab Premium. On GitHub, branch protection and rulesets add to it ("GitHub's own merge rules gate apply too").

## ferry serve for GitLab
Same service, a different intake (2026-11-23): `GitLabService` subclasses `Service` and overrides only
the webhook fast path (X-Gitlab-Token compared in constant time, since GitLab doesn't sign bodies;
dedupe on Idempotency-Key, else X-Gitlab-Event-UUID; Merge Request / Note hooks to the same Jobs).
The HTTP handler calls `service.handle_request(headers, body)` so each backend reads its own
headers. Workspace takes the change ref template and git user (refs/merge-requests/<n>/head,
oauth2). Approvals of the current head only: GitLab has no commit on an approval, so
`GitLabBackend.approvers` compares `approved_at` with the created_at of the newest MR diff version
whose head is the MR SHA; without `approved_at` it trusts approvals only when the project resets
them on push, else counts none (benefits the CI driver too). `unchecked`/`checking`/`preparing`
refuse (GitHub's `unknown`). `ci_must_pass`/`ci_still_running` block in the service
(`pipeline_blocks=True`, like GitHub required checks) but not in the CI driver, whose apply job runs
inside that pipeline. Token: project access token, Developer, api + read_repository.


## The plan rule covers pushers, not only authors
A push into a writer's PR by someone without write access (a bot or App with contents write, a user
who lost access) would otherwise be planned automatically, and a plan runs the pushed code with root
SSH access. `synchronize` (GitHub, `sender`) and MR updates with new commits (GitLab, `user`) now
check the pusher too; a non-writer's push waits for `/ferry plan` like a non-writer's PR.

## GitLab intake gets the same pre-queue checks as GitHub
Both `/ferry plan` and `/ferry apply` check Developer+ in the webhook handler, before a job exists,
and every GitLab job goes through the bounded `_enqueue` (a full queue answers 503 instead of
blocking the HTTP thread).

## Host key checking on by default
The image sets `ANSIBLE_HOST_KEY_CHECKING=True`: without it, anything answering on a host's address
receives an apply's payload, including values decrypted with the vault password. Deployments mount
known_hosts at `/etc/ssh/ssh_known_hosts` (pinned keys or `@cert-authority`). The local lab turns it
off for its throwaway target.

## Retry the code host at startup
`ferry serve` reads the App/bot identity at start so a wrong credential fails fast. Under an
orchestrator, DNS or the network often isn't ready yet, and exiting then just waits for a restart
(the local lab hit it under podman). Transient failures (unreachable, 5xx) are retried with backoff
(`FERRY_STARTUP_ATTEMPTS`, default 8); a 4xx (bad token, wrong repo) still exits at once.

## Replays: dedupe on the body, refuse old events, persist (#11)
`X-GitHub-Delivery` isn't covered by the HMAC, and GitLab's token proves only that the sender knows
the secret, so a delivery id alone can't identify a replay. The state file (`state.SQLiteState`, the
same SQLite file as the locks) keeps both the delivery id and a SHA-256 of the body for 7 days,
capped at 20k rows; a delivery answered 5xx (queue full) is forgotten so the code host's retry
counts. On top, every event's own signed timestamps must be within `FERRY_WEBHOOK_MAX_AGE_MINUTES`
(10) and at most 5 minutes in the future, closes included: a replayed close of a reopened PR would
otherwise free its locks. An event with no readable timestamp is refused. Cost: a manual redelivery
more than 10 minutes late is refused; comment again instead.

## HTTP limits (#15)
Webhook bodies are small, so the cap is 1 MiB (`FERRY_MAX_BODY_BYTES`), chunked bodies are refused
(411), every socket read and write times out after 15 s, and `BoundedHTTPServer` closes connections
past 32 at once instead of starting a thread for each. Still meant to sit behind a proxy.

## Comments are pinned to the head they were written about (#12)
For a non-writer's PR, `/ferry plan` is the vouching step, so it must run what the commenter read,
not whatever the head is when the worker gets there. `--sha <commit>` names it. Without it, ferry
needs to know the head as of the comment's `created_at`. GitHub's `issue_comment` carries no head,
and a commit's dates are the author's to set, so the service records when each head arrived from
the signed `pull_request` events (`state.head_since`: a new head starts its clock, a repeat of the
same head doesn't, older events are ignored). GitLab notes carry `merge_request.last_commit`, and
the MR's diff versions give the server's own arrival time. A head that arrived at or after the
comment, or with no known arrival (a PR older than the service, unreadable versions), is refused
with a note that suggests `--sha`. Jobs from comments are `pinned`: if the head moved before the
worker runs them, they post "not run" and spend nothing. Rejected: comparing commit dates
(forgeable), and trusting the head at webhook time (the race the issue describes).

## Apply gates before credentials (#13)
`Engine.apply_precheck` runs `_apply_blockers` (apply_checks, the policy check, the scope compared
with the plan) with a runner that can't run, and posts the refusal. Only inventories that pass get a
`job_credentials` block, where `apply()` checks everything again.

## Unlock on close from the lock table (#14)
Unlocking read `ferry.yaml` from the default branch to list inventories, so an unreachable git
remote failed the job and leaked the lock (it isn't retried), and an inventory removed from
ferry.yaml kept its lock forever. `LockStore.release_all(holder)` deletes by PR number (SQLite,
memory and tag locks). The job first asks the API whether the PR is open again (a quick reopen
keeps its locks); if the API can't answer, the fresh, verified close event is trusted. Losing the
state file frees every lock, documented in the README.

## Metrics and job history without dependencies (#16)
`ferry.metrics` writes the Prometheus text format itself (counters, gauges, one histogram). It's
small, and the image stays `PyYAML` + `cryptography`. Label values come only from fixed sets
(`ACTIONS`, `RESULTS`, `REJECT_REASONS`), and the fixed series are emitted at zero, so a webhook can
neither add series nor smuggle text into `/metrics`. Rejects are classified from the intake's answer
(`reject_reason`) in `Service.receive` and the HTTP handler, the same for both backends. Job history
is a bounded `jobs` table in the state file (`FERRY_JOB_HISTORY`, default 200), served read-only at
`/jobs` without error text or reasons, for the same reason `/healthz` has none.

2026-12-29: a watcher outside saw `refused` and no why. `cause` is a value from the fixed set in
`why.py`, in a new column that older versions ignore. It is named where the text is written (`Why`, a string that knows
its value; `cause` on an exception, or `because()`), never guessed from the text. Each value has a kind: act on the
change, wait, look at the hosts, ferry's side, the run. ferry's side and the run must not be mixed up, so a run without a
failed host is `other`: a missing module can be either's fault. Turned down: the comment's
text (no login on `/jobs`), and filling `reason`: it is the operator's words, and `closed` in it is how a restart
finds unlocks. The set is part of the HTTP answer: add values, don't rename them. After a restart the signed
results carry no cause, so a job closed then has `restarted`, or what its results show.

## Ack, then edit that comment into the result (#89)
A queued plan, apply or `/ferry unlock` posts one comment at once and the worker edits it to
`running` and then replaces it with its first result (`Service._post_result`, also what the job's
engines post through via `_JobVCS`). The plan record stays the last line of a comment by ferry's own
account, so `Engine._latest_plan_or_unlock` and invariant 8 are unchanged. That function takes the
newest record by comment position, and an edited comment keeps its creation position, so ordering
had to be kept: (1) the ack is posted and the job queued under one mutex (`_enqueue_mutex`), so acks
on a change are in queue order, which is the order jobs run; (2) when a job has to write a new
comment (an edit failed, a second inventory), every job queued before that moment has an older ack,
so `_fence[pr]` records the queue seq and those jobs write new comments too. Without the fence, a
plan that fell back to a new comment would sit below the edited ack of an unlock queued after it
and look newer. Rejected: ordering records by their `at` field (would change what makes a record
trusted), and deleting acks (notifications are already sent; a quiet skip edits the ack instead).
Automatic plans into a base branch ferry doesn't handle get no ack (bases from the last
`ferry.yaml` loaded). Jobs are opened in the state file at enqueue (`result` `queued`/`running`,
the ack id in a column `/jobs` doesn't serve); at startup `recover_acks` closes the ones a restart
left behind. A rate-limited progress line during long runs was left out: the runner has no event
stream to hang it on yet.

## Operator tag selection
See [operator-runs.md](operator-runs.md#operator-tags-are-intent-not-authorization): tags are audited intent, not a credential boundary.

## Run-only service without code-host write authority
James, 2026-11-30: operator runs need a service before the GitHub App is available. An explicit
`FERRY_MODE=run-only` uses a read-only repository token rather than waiting for App installation;
no code-host write authority is needed to fetch the trusted default-branch config and head.
The token is re-read from its file for each fetch and reaches git only through an environment
HTTP header, never argv, the remote URL or `.git/config`. Webhook/App/GitLab/executor settings
are refused rather than silently ignored, so a migration cannot accidentally leave PR intake off.
No webhook worker, comment/check client, ack recovery or drift scheduler starts in this mode.
The operator API retains verified identity, both allowlists, SQLite locks, short-lived credentials,
lease expiry and the default-branch-head gate for apply. Rejected: a local config snapshot, which
could drift from the reviewed default branch and keep authorizing stale inventories or subjects.
Startup checks the trusted config, and every run fetches it again; missing config fails closed.
See [operator-runs.md](operator-runs.md#run-only-service) and [summary.md](summary.md).

## Plan task selection is reviewed intent, never an apply override

Explicit `/ferry plan --tags/--skip-tags` uses the operator-run validator and preserves each list
exactly in the trusted marker. Apply takes no selectors; its runner uses the marker's lists.
The service snapshots the prechecked plan and refuses a changed record after credentials, rather
than silently applying a different selection. Old markers without tag fields still mean default
Ansible task selection. Plan and apply comments identify partial selection; existing job columns
hold lists and multi-inventory result logs retain per-inventory selection, with no metric labels.
Autoplan and drift never inherit selectors. The CI driver ignores selectors in automatic push/MR
pipelines, unlike FERRY_LIMIT: task-selection carryover must not make an autoplan partial.
Unlike host limits, tags need no host-resolution run:
Ansible interprets them directly (also in the executor). Native `always` and `never` semantics
match `ferry run`, not a new ferry policy; tags can skip guards and do not restrict credentials.
See [task selection](../docs/concepts.md#selecting-tasks-in-a-plan),
[security](../docs/security.md#partial-task-plans), and [summary](summary.md).

## Plan limits are resolved by Ansible, recorded as a run limit, and never given at apply
#102, 2026-12-01: one host down on purpose made every MR plan unclean. `/ferry plan --limit PATTERN`
narrows a plan; apply takes no limit. ferry checks only the characters (no `@` limit file, no
templates, no spaces) and lets Ansible resolve the pattern and the scope in the runner
(`ansible/playbooks/resolve_limit.yml`: one debug task on localhost with the `inventory_hostnames`
lookup), because the inventory may be a plugin or script from the change and only the runner runs
change code. Concatenating the user pattern onto the scope's `--limit` was rejected: Ansible applies
`&` and `!` after every union in a pattern list, so `scope,&a,b` means something else than intended.
ferry records `run_limit` instead: the scope's patterns with `!host` for each excluded host, or the
remaining hosts by name, whichever is shorter. Apply passes exactly that string. Excluded hosts are
shown, never counted as unreachable. A marker with a `user_limit` but no readable `run_limit` refuses.
A durable "parked" host marker (#102 item 5) is left for a follow-up.

## API contracts and explicit optional capabilities
James and Pip, 2026-11-30: deployed services can lag their CLI; silently ignoring a new request
field can execute an operation the service never audited. API 2 adds public version discovery,
a version header on every API response, and rejection of unknown request fields. Every request
or response contract change bumps the API integer; optional capabilities also get a feature name.
One registry advertises only implemented capabilities. Commands/flags declare required features,
checked once per invocation before git, credentials or Ansible; a missing endpoint means API 1
without features. Missing, malformed or unreachable capability evidence never authorizes a new
operation. Rejected: package-version comparisons or accepting unknown fields for convenience;
features allow a newer service without requiring equal API integers. Keep the tags response echo
as an independent safeguard when tag selection lands. See [API contract](../docs/api.md) and
[operator runs](operator-runs.md).


## Operator skip tags preserve ordinary Ansible intent
James, 2026-12-01: routine applies exclude a telemetry role, while verification runs select only
verification tags and narrow checks use check/diff first. `--skip-tags` mirrors `--tags`: shared
validation, one argv value, exact persisted list and service echo. API 3 `run.skip_tags` prevents
older services silently ignoring that intent. It is not authorization: operators can skip
repository guards and certificates are unchanged. See [operator runs](operator-runs.md) and
[API](../docs/api.md).

## Operator limits resolve on the operator, before credentials
James, 2026-12-01: routine runs narrow to a single host or small comma list, selecting a role and
checking with diffs first. Reuse plan limit validation and its Ansible resolver on the clean,
published operator checkout before signing, not inside the privileged service: inventories can
execute code. API 4 `run.limit_checked` records/echoes the asserted hosts; mismatches never execute
the target playbook. Full lists belong in private logs; jobs expose only the count and existing
limit. Dynamic inventory is not frozen, and neither hosts nor check mode constrain certificates.
See [operator runs](operator-runs.md) and [API](../docs/api.md).

## Startup service secrets from OpenBao
James, 2026-12-01: deployments should need no wrapper scripts or templated secret files.
Use `_OPENBAO` beside existing `_FILE`/inline names, with exactly one source per secret.
Read KV v2 once with the existing workload login; revoke immediately, retain values only in
memory, restart for rotation. Startup retries transport/5xx only and suppresses upstream
error bodies. This is service configuration, not an HTTP API contract change.

## SSH host pins belong to trusted repository configuration
James, 2026-12-01: deployments should need no wrapper scripts or templated files. Put one
repository-wide `ssh.known_hosts` file alongside default-branch configuration, rather than
per-inventory copies or scheduler-written `/etc/ssh` files. Reject escaping, absent or empty
files before signing. Services/executors use the shared trusted checkout; operator starts
return an exact snapshot which the CLI materializes in its temporary run directory.
Host CA entries pass through unchanged. Configured pins require strict checking and conflict
with the lab bypass flag; unset preserves existing SSH behavior. API 5 `run.known_hosts`
is necessary because the operator start response changes; new CLIs require it for base runs
too, otherwise an old service could silently omit policy. Upgrade service before CLI; old
CLIs cannot enforce these pins. Adding the config schema invalidates old plan digests.
See [configuration](../docs/configuration.md#ssh), [API](../docs/api.md), and
[operator runs](operator-runs.md).

## A finished apply never leaves its status pending; no-host plans have nothing to apply (#117)

Pip/James, 2026-12-02: GitLab refuses a running -> pending transition, and ferry treated that 400
as harmless, so a refused apply's "pending: not applied" never landed and `ferry/apply: <inv>`
stayed `running`. The MR pipeline then never finished and merge-when-pipeline-succeeds never
fired. Every apply that ends without applying now ends its status terminal: a refusal is `failure`
with `refused: <the comment's first reason>`; inventories a bare apply didn't reach, and any
leftover running status, are `canceled` (GitLab) / `failure` (GitHub, which has no canceled)
with `not run: ...`. A later apply sets the status again (GitLab starts a new one after a
terminal state). A clean plan that matched no hosts (`counts.hosts == 0`, as well as `noop`)
sets apply `success: nothing to apply` at plan time, and a bare apply skips that inventory without
checking its rules, but only when the plan is of the applied head and current ferry.yaml
digest; anything else, and a named apply, is checked as before. The inventory still gets an
apply status (success) so a required-status setup naming it keeps working.
`apply.require_inventory` is no longer needed to work around an empty inventory. Service-only:
no plan marker or API change, so older appliers are unaffected.

## Fewer round trips: auto-pass unchanged, auto-rebase, same-diff approvals (2026-12-04)
Three `apply` switches, off by default (a public tool keeps its old behaviour), on for the homelab
repo. Asked for because 0-change applies, "N commits behind" refusals and rebases that dropped an
approval each cost the maintainer a round trip per MR.
- `auto_pass_unchanged` (per inventory too): set in `Service._plan_status`, never in the engine. Only a
  whole-change plan (no user limit/tags: those don't cover the change), clean, `hosts > 0`, 0 changed and
  0 failed tasks, marker without `behind` (the engine records it when nonzero or unknown), and the MR
  head re-read live after the plan. A bare apply skips it via `nothing_to_apply(..., auto)`; a named
  apply is checked as ever. Nothing runs, so nothing changes a host without an approval. Known gap,
  accepted: check mode is a prediction; a task that can't run in check mode isn't applied either
  (same as any unapplied plan; drift on main shows it).
- `auto_rebase` (GitLab `rebase()` only; GitHub has no backend method, so nothing happens there): in
  `_plan_or_apply` after the base check, before checkout and credentials. Server-side rebase, never a
  push from ferry, so commits ferry hasn't seen can't be lost. The job ends with one comment (it replaces
  the ack); the rebase's MR update hook (oldrev, user = ferry's bot, a Developer) plans the new head. An
  apply that triggered it is not continued: the new plan may differ, so a person applies again. Any
  failure (conflict, draft, has_conflicts, 403, timeout) falls through to the old warning/refusal.
- `keep_approval_on_same_diff` (GitLab): `approvers(same_diff=True)` maps each older approval to the diff
  version that was the head at `approved_at`, and counts it if that version and the head's version have
  equal GitLab `patch_id_sha` AND equal ferry fingerprint (paths, modes, flags, diff text verbatim with
  only hunk-header line numbers removed). Both, because patch-id ignores whitespace and YAML doesn't.
  Fails closed on anything not fully sent. GitLab CE keeps approvals across pushes, so no project
  setting is needed. The contributor rule still applies to who approved.

## Job traces from the events file, not from inside Ansible (2026-12-11, #134)
OpenTelemetry traces for `ferry serve`, to see where a job's time goes. `ferry/tracing.py`; off
unless `OTEL_EXPORTER_OTLP_(TRACES_)ENDPOINT` is set; `ferry[tracing]` extra (the image has it).
- Play/task spans are rebuilt in the service from `t` stamps the `ferry_events` callback writes (new
  `play`/`task` start lines; `results.RunResult.timeline` keeps timing only, never msg/diff/args). The
  callback runs in `ansible-playbook`, often in the executor container, which has no collector access and
  needn't have OpenTelemetry; the events file already crosses the socket. `TRACEPARENT` is still set for
  ansible (in the request env, so over the socket too) so community.general.opentelemetry can join.
- Root `ferry.job` starts at webhook arrival (`Service.receive` stamps a thread-local; `_enqueue` copies it
  to `Job.received_ns`/`queued_ns`); `ferry.intake` and `ferry.queue_wait` are explicit-time spans.
- Span helpers are no-ops without a tracer: no OTel import on the hot path. Exceptions record type only;
  `_clean` drops secret-shaped attribute names (tests assert the credentials spans' attribute set).
- Trace id goes in `/jobs.trace_id` and a `<sub>trace …</sub>` comment footer, outside the signed marker:
  digests and markers don't change.
- No exemplars on `ferry_job_duration_seconds`: `/metrics` is hand-written classic text format, which has
  no exemplar syntax; adding OpenMetrics negotiation was out of scope.
- The CLI driver (GitLab CI) doesn't set up tracing; only `serve` does.

## SSH key types are configuration, in one registry (2026-12-17)
Key types change with the CAs that sign them (ed25519, then ECDSA P-384 for one deployment, a
post-quantum type later), so no code path names an algorithm.
- `ferry/sshkeys.py` `KEY_TYPES` is the only description of a type: ssh-keygen arguments, file name,
  public key algorithm and wire fields. Public keys and certificates are parsed from the OpenSSH wire
  format with those field checks, not with `cryptography`'s key loaders, which won't know future types.
- Selection is runtime config: `FERRY_OPENBAO_SSH_KEY_TYPES`, preferred first. Jobs use the first;
  the run API accepts any listed type; `/api/version` advertises the list (`run.ssh_key_types`, API 6)
  and `ferry run` generates the first it knows.
- Default `ed25519` keeps pre-0.13 behaviour exactly; a CLI facing an older service uses ed25519.
- Not configurable on purpose: defining new types in config. ssh-keygen arguments from config would
  be a command-injection surface, and a new type needs code-level tests against real OpenSSH anyway.


## Change-first report, outliers first (#146, 2026-12-18)
A real plan for one new host plus a role change was 59 KB, 1,523 lines, 38 collapsibles and still cut
11 results. The reviewer's question is "what does this do to the fleet, and only what I expected?"
(James 2026-12-18: outliers first for the whole report). `ferry/report.py` builds the report from the
same `RunResult`; `render.plan_comment/apply_comment` keep their signatures and lay it out.
- Expected is derived from scope (roles + the roles that pull them in, host_vars hosts, group_vars
  groups); files ferry can't attribute (site.yml, known_hosts, unknown) add nothing, so their effects
  show up as "not from this change". The PR body's `ferry-expect:` line *replaces* a key it names
  (so it can also widen, e.g. `roles=ssh_known_hosts`); `classes=` narrows. A comment flag
  (`/ferry plan --expect`) was not added: it would thread through the command parser, job queue and
  marker for little gain over the description line.
- Classes come from inventory groups the callback emits once per host (`groups`, names only). First
  match in `report.classes` wins, so overlapping groups (printers that are also Pis) are fine.
- Fingerprints group identical raw diffs first; masking the host's own name only merges single-host
  variants. Masking first split fleet-wide files that list every host (a known_hosts file) into one
  variant per host.
- Divergent = a minority variant inside a class whose majority has >= 2 hosts. Gap = reachable class
  peers without a change that >= 2 peers get and that more peers get than miss. Both only for
  expected changes; unexpected ones are already listed.
- `report` is presentation: excluded from `Config.digest()`, so changing classes never invalidates a plan.
- Publishing is optional per backend (`publish_report`, like `rebase`), best effort: a failure keeps the
  details in the comment (up to `max_comment_chars`) with "not published (status)". GitHub: a completed,
  neutral check run (needs Checks: write; summary then text, 65,535 chars each). GitLab: a project
  upload, plain text (GitLab serves uploads as files, so no markdown escaping), linked `/uploads/...`.
- The callback now also emits `target` (the task's templated `dest`/`path`, absolute, never for
  censored results) so diffs name the real file, not `~/.ansible/tmp/...` copies of templates.
- The comment budget fits every change's line first, then adds drill-down diffs smallest first; a
  diff over 40 lines lives only in the full report. Summaries are HTML: ferry's bold/code become
  `<b>`/`<code>`, and only safe-charset names are ever put in code spans.

## A report-only ferry.yaml change doesn't widen scope (#150, 2026-12-18)
`report` is display-only and already outside `Config.digest()`, but any ferry.yaml change still planned
every host, so adding `report.classes` needed a whole-site apply. Now, when the engine's cfg is the
default branch's (`config_from_default_branch`, set by `ferry serve` where repo = the change's head),
a head ferry.yaml whose digest equals the default branch's counts as ignored ("only display settings
(report) changed"). Judged on the parsed config, so comments/formatting-only edits pass too; any other
key, or a head file that doesn't load, keeps "everything". The CLI driver loads ferry.yaml from the head,
so it has no base to compare and keeps the old rule.

## Plain patterns that match no host in an inventory are a no-op plan (#151, 2026-12-18)
#120 resolves play patterns with Ansible before planning; plain-pattern scopes (`--limit macos_build`)
were run as-is, and an inventory without that group made ansible-playbook stop with "leaves us with no
hosts to target", rc != 0, no host: a failed plan that blocked the MR (infra config repo: a macOS role
MR failed its `fleet` plan). Resolving every plain pattern up front would cost an extra Ansible run on
every plan; instead the plan reads that exact message, with no host run and no `--limit` of the user's,
as resolved-empty: noop, `narrow` = the patterns, lock released, and apply's scope check accepts it
for the same patterns. Any other early failure stays a failed plan.

## Audit pages are records ferry serves, not reports a code host hosts (#152, 2026-12-18)

James (2026-12-18): the report should be an audit page served from ferry, a permanent link with an
audit trail, holding the roll-up and then the full output of changes.

- **Store:** a second SQLite file (`FERRY_AUDIT_DB`) next to the lock DB, not the lock DB itself: the
  lock DB is operational state (people delete and restore it); the audit file only grows. One row
  per run, zlib-compressed canonical JSON. No object store: the deployments already back up the
  state volume, and SQLite needs nothing new.
- **What is stored:** data, not HTML. The page is rendered on every view, so renderer fixes reach
  old records and the hash stays over the facts. Everything is redacted before storing, with the
  comment's rules (sensitive-path diffs hidden in diffs, events *and* the raw stdout).
- **Immutability:** insert-only API, a duplicate id refused, SQLite triggers abort UPDATE/DELETE,
  no write route. Tamper evidence: sha256 over the canonical bytes (served as-is as `record.json`),
  a seal (HMAC of `id:sha256` under a key derived from the webhook secret) and the id + hash in the
  comment's signed marker. A page whose bytes or seal don't match says so and answers 409.
- **Ids:** ULIDs, not the trace id: tracing is optional and a trace can hold several runs (two
  inventories).
- **Access:** ferry trusts a forward-auth proxy's user (and groups) header rather than running its
  own OIDC login: the homelab already has authentik forward auth, and oauth2-proxy covers GitHub
  org SSO / any OIDC at work. `FERRY_AUDIT_PORT` puts the pages on their own listener so only the
  proxy can reach the header-trusting code.
- **Mirrors stay:** the GitHub check run / GitLab upload full report is still published when
  `report.publish` is on; the comment links the audit page first.
- **CI driver:** records nothing (no service to serve pages from).

## Deferred hosts and catch-up (#154, 0.16.0)

- **Contract:** one host fact (`guard.defer_fact`, default `ferry_defer`) =
  `{"reasons": [non-empty str], "until": ISO-8601?}`, read only from a host that then fails. ferry
  knows "a list of strings and maybe a time", nothing about printers or apt. Malformed = not a
  defer (the failure counts as before); `until` normalised to UTC, unreadable = no ETA. The guard
  still fails with the busy marker, so an older ferry shows *blocked*.
- **Apply without new state:** the signed plan marker carries `deferred` + `apply_limit`; apply runs
  that limit and can't be widened. All-deferred apply is refused (nothing left to run).
- **Catch-up tracks state in the lock DB** (`deferred`, `applied` tables in `SQLiteState`), not in
  markers: it must outlive the change. Rows wait in `merge` until the code host says merged (polled
  by the catch-up tick, so a missed close webhook doesn't lose them), then `pending`.
- **When catch-up may apply:** only while the default branch's *tree* equals one of the last 20
  trees ferry applied cleanly to that inventory (sha match as fallback). Trees, not shas, so
  merge commits / squash / fast-forward all match the applied head. Anything else on main was never
  planned against those hosts: "superseded", left to the next change. Considered "re-plan whatever
  main is": rejected, it would apply unreviewed-against-these-hosts commits by itself.
- **Per-host outcome:** catch-up plans the pending hosts (check mode), applies only those that
  planned ok/changed and aren't deferred; others keep their row and are re-checked at `until` or
  every `FERRY_CATCHUP_INTERVAL_MINUTES`. A later clean apply of the host by any change drops its row
  ("covered").
- **Where it's recorded:** catch-up runs are audit records of their own (`catch-up plan/apply`,
  `catchup_of` → the skipping run). The skipping run's record is immutable, so outcomes go in an
  append-only, sealed `audit_followups` table and render as a section on its page. MR notes only for
  outcomes a person may care about (applied, superseded, not clean, apply failed, covered); "still
  deferred" stays on the audit page so a long job doesn't flood the MR.
- **Overdue** is a gauge, not a notification: `ferry_deferred_hosts_overdue` (pending longer than
  `FERRY_CATCHUP_OVERDUE_HOURS`) for the deployment's alerting.
- **Lock fix found on the way:** the service pre-takes the inventory lock before `Engine.plan`, whose
  policy check could then refuse and leave the lock held. A plan refused before it ran now releases
  a lock it took itself (not one the change already held).
- **Catch-up expectations (#158, 0.17.0):** a catch-up applies the original run's approved change set,
  so its roll-up's "expected" is that run's expectation (roles/hosts/groups/classes, kept on the
  deferred row as `expect`), labelled "Expected (catch-up of <run>)". Rows from before 0.17 carry none:
  their hosts are the expected set (they are the hosts the change targeted). Before this, the catch-up
  report had no scope, so every change it made read as "not from this change".
- **One catch-up job per inventory at a time (#159):** the inventory stays in `_catchup_queued` until
  the job *ends*, not until it starts; a tick during a running catch-up no longer queues a second job.

## Live run view (#156, 0.17.0)

`/runs/<id>` is the run's page from the moment ansible starts until forever; it seals in place into
the audit record. Design: docs/design/live-run-view.md (with its "As built" list).
- **Run id at ansible start, not at queue time.** Before that, every gate can still refuse, and a
  refused run has no record to become; ids handed out earlier would need refused/superseded pages.
  The "running" ack edit carries the link; the first failure edits it once more.
- **The server folds events into the page model and streams HTML fragments ("patches"), not raw
  events.** One producer renders each fragment once for every viewer; the browser script only places
  fragments (append-if-absent, replace-by-id keeping `open`, set text), so the templates live in one
  language and a late joiner's server-rendered snapshot and the stream agree. Raw events are in the
  sealed record (`events.jsonl`).
- **Redaction:** the producer runs each raw event through the record's own functions
  (`audit._diff_parts`, the job's Redactor); a test checks a credential value and a sensitive path
  never reach a patch, the log or the page.
- **Throttled:** bar, class board, coverage counts and "so far" are re-rendered at most every 0.5 s
  (a timer flushes the tail); ok/skipped are counts. A 200-host × 40-task apply (8 000 events) is
  ~135 patches.
- **Append-only stream log** (`live_events`, triggers refuse UPDATE/DELETE), so `Last-Event-ID`
  resumes from it and a stream can be replayed after the run left memory. `live_runs` is bookkeeping
  (started/ended/outcome/scope for the ETA, host classes for the sealed board), outside every hash:
  the record and its sha256 mean exactly what they meant in 0.15.
- **Fan-out in memory** (`LiveHub`, a Condition per run). Single replica only; the hub is the swap
  point for an external pub/sub. Cheap per viewer: each patch is framed once (the SSE bytes live in
  the log), the producer publishes a burst with one DB transaction and one wake-up, and a viewer's
  stream wakes at most every 0.25 s (`STREAM_GAP_SECONDS`). Measured: 50 viewers on a 200-host run
  cost about what 1 does (numbers in the 0.17.0 PR); before the batching they cost ~28% of a core. Caps: per run and in all; streams give back their
  `BoundedHTTPServer` slot (`detach`) so viewers can't starve webhooks.
- **Producer seam:** `AnsibleRunner.on_event`; the runner tails the events file (`EventTail`), the
  executor forwards lines as `{"ev": line}` only when the request says `"live": true` (an older
  service never sees them). A runner that doesn't stream (older executor, tests) gets its events fed
  after the run, so the page still seals.
- **Seal in place:** the page fetches its own URL once and swaps `#main`, keeping open `<details>` by
  id and the reading position (anchor: the open change/host nearest the middle). The sealed page
  keeps the live page's ids (`ch-C<n>`, `host-<hash>`), change rows collapsed, Unexpected open, the
  bar pinned (James's picks on the five open questions, 2026-12-18).
- **ETA:** middle half of the last five sealed runs with the same action, inventory and scope; none
  under three. History starts with 0.17.0 (no backfill from old records: they don't carry a start).

## A page per job, beside the run's (#198)

One link from the first comment on needs an address before there is a run. The run id stays late (above): a
refused run would else need a page where a record belongs. So the job has its own page, `/runs/job/<ULID>`,
and `JobPage.target` names the run to show on it while the job has one inventory, live or recorded.

- **Under `/runs/`**, so that a proxy rule and the login for the records cover it. Not `/jobs`: that path is
  the unauthenticated history.
- **The run is shown under the job's address, no redirect** (review of #204): a browser asks its own address again at
  every change, and `/runs/<id>` knows how Ansible ended, not how the job did. With the 302 of the first version who
  opened the link during an apply stayed on a green record when ferry then couldn't save the rest. Same renderers;
  `/runs/<id>` itself is as it was. Not chosen: the run's address with the job in it (`?job=`), a second thing for
  every reload, stream and link to carry. Only a run opened from an overview has one, `/runs/job/<id>/<run>`, and it
  becomes the overview when the run is over: the job goes on there.
- **A job's record shows only once the job is over.** Between the seal and that, `live.js` keeps the run in view under
  the job's bar and listens to the job's stream. A run that is over always gets a last word on its stream (`seal` or
  `end`), or a browser that has all of the log would ask again for ever.
- **State is one JSON row** (`live_jobs`), rewritten at every step, in the audit database: the page has to answer
  after a restart, and the state file's job rows are pruned and their numbers start again when it is lost. A
  row is found by number *and* the time the job's row was opened, action, change and commit. It is outside
  every hash, like `live_runs`.
- **The page is stored before its link is posted.** Not stored: no link, and the job runs as it would without.
  A page error never stops a job (`Service._page`).
- **Its reason is the comment's text,** redacted again and saved before the comment is posted (`tell`), so the
  page never says more than the change does, and a kill in between doesn't lose it.
- **After a restart it ends when the change has been told, with the same words** (`_recover_job`, `restarted`).
  Until then it is held open (`hold`) and says that the comment may be out of date: "Interrupted" on the page beside
  "running" on the change would make a reader choose. The first end stands; a later try at closing the row
  changes nothing.
- **`_recover_pages` closes what is left:** a page whose job's row is closed lost only its own end, so it takes the
  row's result and points to the comment. A row counts only if it isn't older than the page and no newer page has
  its number: an older copy of the state file must not close a newer job's page. Every read there that fails sets
  `_pages_left`, for the worker to ask again: `_unread` is empty when only a page is open. A page not taken over yet
  answers its stream with 503, so its browsers wait.
- **The page waits for an apply's `ran()`** (#194): the record is stored before ferry knows whether it can save the
  rest. For an apply that couldn't, the page and its status stay on the job, since the record alone reads as success.
- **The stream sends the whole small page at every change,** not patches from a log: the last state is all a
  late viewer needs. Same caps, same slot handling as a run's stream. Its version starts at the clock's seconds in a
  page taken over from an earlier process, so a browser that reconnects is never ahead of it.
- **Edits per job are unchanged:** the link is in the text of edits that were made anyway.

## In-flight plans (#136)

Match after authorization and head pinning, under the producer mutex, through the end of the run.
Only the newest overlapping job can cover a request: an older plan across an unlock or a different
selection would leave a different record for apply. Link to the ack instead of editing it from
intake: a racing worker may already have written the signed result there. Never reuse a finished job,
nor one with a result already out: whoever asks then may have read it. "Covers your request" is a
promise, so the people told so ride along on the job (`Job.shares`) and are queued themselves when it
ends without an outcome for what they asked. Not after an error: the linked comment reports that.

## Stopping (#175)

The running job finishes, queued ones are told and dropped: draining the queue could start an apply
during a stop. The port stays open for the wait, because `ferry run` ends its playbook when one lease
renewal fails; webhooks get 503 before the delivery dedupe, so a redelivery counts. One ferry at a
time runs jobs on a state file (`flock` on `<state file>.owner`, dropped by the kernel with the
process). A second one answers health checks but refuses new work until recovery, so another
process cannot mistake its queued work for interrupted jobs. Lock errors never grant ownership; refusing to start would block a rolling update that
waits for the new container to be ready. The executor finishes its playbook on SIGTERM, because a
Kubernetes pod signals all containers at once.

## Ownership before database access

The service CLI constructs deferred state and lock handles, and defers the operator-run schema
and audit store. Claim `<resolved state file>.owner` before any SQLite connection, initialize and
migrate all stores, recover interrupted work, then leave standby. Both code hosts and run-only
use the same lifecycle. Memory stores keep their existing independent behavior. A standby serves
liveness/version and process-local metrics only; all database-backed routes refuse with 503,
including lease renewal, because reading is database access too. `ferry_standby` distinguishes it
from an idle owner; unknown database gauges and queue depth are omitted.

Shutdown retains ownership through worker/scheduler/lease-thread joins and main/audit listener
handler joins (including detached streams), then closes audit storage before releasing the lock.
Joins have no deadline, because releasing under a live database user is the failure this prevents.
To keep a client from holding the lock with a slow request, its socket is shut down after five
seconds; the handler still runs to its end and is joined.
Per-operation state, lock and lease connections use explicit closing contexts. Startup failure
also closes initialized stores before releasing ownership. External SQLite readers must not
bypass this advisory contract. Each audit path belongs to exactly one state-owner path.

Audit uses DELETE rollback journaling, including local deployments. Serial production and
in-process serialized audit access do not need WAL's cross-process reader concurrency. Avoiding
WAL removes its shared-memory coordination requirement; WAL explicitly does not work across
machines on a network filesystem (https://sqlite.org/wal.html). This is not network-storage
support: filesystem locking, cache coherence, durability and eviction remain unverified and
unsupported, and a retained owner handle cannot detect remote ownership loss. Keep local storage.

On upgrade, SQLite itself recovers/checkpoints existing committed WAL content when changing
journal mode under exclusive service ownership. Keep WAL/SHM sidecars; never remove them manually.
A conflicting reader makes the transition fail closed. Tests crash a WAL writer and verify data
retention, DELETE mode and integrity after reopening. All pre-fix copies, including 0.18.1, must
be fully stopped before upgrade because they can open databases without owning the lock. Older
0.17.5 additionally needs the legacy drain procedure. No digest or configuration change.
See [serve](../docs/serve.md#stopping-the-service) and [operations](../docs/operations.md#metrics).

## GitLab webhook receipt (#137)

Keep authorization before enqueue and send a length-delimited HTTP response before the
remaining work on the same bounded handler. This avoids a second job queue. Only read-only
identity and permission calls can outlive the four-second wait, with at most one outstanding
lookup per connection slot in aggregate. The handler alone decides whether to proceed.
A receipt is not durable: a service killed before the ack loses it (as it did before the early
answer, but then GitLab's log showed a failed delivery). GitLab does not retry a failed delivery,
so a refusal after the answer has to be said on the MR and counted. Keep separate signed
inventory results; no change to which marker an apply can trust.

## Separate active work from job history
Keep the finished-history contract of #90: the local lab polls the newest result with
`/jobs?limit=1`. The sibling `active` array comes from the worker queue, not SQLite:
history is bounded, writes are best effort and scheduled work need not have an ack.
Report only id, action, state and the state transition time. Return null rather than
claiming idle on standby or blocking a history reader behind a forge request.

## Named playbook projects have separate plans and one aggregate inventory gate

`playbooks` replaces the legacy `playbook` with ordered mappings containing `name`, `path`, optional
`inventory` and `autoplan` (default true). Under `serve` this is trusted default-branch configuration;
playbook content still comes from the change. The command selector `-p` / `--playbook` is a project
name on both plan and apply. Repositories with only `playbook` retain the 0.18.2 digest. Import-path
normalization also applies there: a changed `..` import now targets its own plays' hosts, not all hosts.

Bare and automatic plans discover affected automatic projects, compute each scope independently,
and produce one signed marker per inventory/project. Replanning one retains siblings' markers.
Affected manual projects are listed with explicit plan commands and remain part of the inventory's
merge requirement. Bare apply selects every affected automatic project, even with no plan or a
stale plan. It selects affected manual projects only with a trusted current-head plan; omitted
manual projects keep the aggregate gate closed. Configuration, scope, age, applicability and all
other gates are prechecked for the entire selected batch before running any. Execution follows
project YAML order across inventories, visiting inventories in their configured order for each
project, and stops at the first execution failure.
Each apply is tied to its own exact signed plan digest; a failed batch does not roll back earlier applies.
A durable signed apply-start record invalidates prior completion before the runner starts. It is never
stored in an editable ack, and only a later clean result reopens that project's gate.

Scope adds one named-project rule: a file in another configured playbook's `import_playbook`
graph does not widen this project's scope unless it is also in this project's graph. Exclusion requires
every configured graph, including the current one, to resolve without templated, missing or
outside-repository imports. Role, host-variable, group-variable and unknown-file rules are unchanged. An unknown file outside
every configured playbook's import graph means every host.
A play that reads another role’s files by path is not planned when only those files change.

`ferry/apply: <inventory>` is the intersection of completion for every affected project: an apply
matching its current plan, a clean no-host/noop plan, or a qualifying unchanged plan when
`auto_pass_unchanged` is enabled. One project's apply cannot satisfy an unapplied sibling. Locks
remain inventory-wide and persist after apply; a no-host sibling cannot release another project's
working lock. Close, merge and explicit unlock retain their existing release semantics.

Drift checks all enabled projects in inventory/file order, or the legacy default when no named projects exist.
Named projects are not added to deferred-host/catch-up tracking, including the first project:
catch-up executes the default playbook and cannot safely substitute it for a named project's code.
For each named project/inventory, an apply reporting skipped or deferred hosts leaves completion
incomplete. This state is derived from existing trusted signed plan/apply markers across all heads
of the change; it needs no new marker field or per-host tracking. Pushes, new plans, narrowed plans
and narrowed applies do not clear it. Only a full successful apply with no skipped or deferred hosts,
or a full nondeferred plan qualifying as nothing to apply under the existing no-host/noop or
`auto_pass_unchanged` rules, clears it. Full means no user `--limit`, `--tags` or `--skip-tags` on the
plan or apply; a scope-derived limit counts as full. Explicit-limit completion without an earlier
deferral is unchanged.
Comments name the hosts to revisit before merging. A plan-time deferral excludes them from its
apply limit, so recovery needs a new full plan once they are free, then apply if needed. A deferral
during apply permits a full retry that rechecks live host state: apply it again once they are free,
or plan it again. Both paths require no user host or task selectors and add no catch-up.
Pending legacy rows are retired without execution after migration to named projects, since their
records have no playbook identity. The legacy-only catch-up workflow remains unchanged. Switching to
or changing plan/apply-relevant named-project configuration changes the digest and requires fresh plans;
project drift participation is excluded. Empty
`playbooks` is omitted from the digest for legacy compatibility. See [operator concepts](../docs/concepts.md#named-playbook-projects)
and [configuration](../docs/configuration.md#named-projects).

## A failed delivery is unseen again (#195)
A delivery's keys are saved before it is handled, so that two copies at the same time are one job. If
handling fails, they are forgotten: on an exception, on a 5xx, and on GitLab also when the failure comes after
the early answer or an access check gave none in time (`_intake.failed`). The one test for "handled" is
whether the job went into the queue (`_intake.queued`): then the keys stay, whatever fails after it.
A refusal is handled too, whether or not its reply gets out (`_say_refused`): the answer to a post can be lost
while the reply is there, and the same event sent again after someone got access would run what was refused.
Not covered: a kill between saving the keys and queuing. For that, the keys and the job's row would have to
be saved together; the queue is in memory, so the job is lost then anyway, and a new comment is the way on.

## A restart believes the change, not the job row (#194)
The row is written after the comment, so an unfinished row can't tell "died in the run" from "died after
posting". The posted result is the one durable, signed record of what happened, so `recover_acks` reads it.
A result's marker carries `job` (the row's id) and, on the job's last result, `end` (one of
`metrics.RESULTS`), plus `not_run`/`stopped_by` when an apply stopped before some inventories. All are under
the MAC. `at` must not be older than the row: ids start again when the state file is lost. Commit, action
and inventory must match too.

- **Why in the marker, and not a "result posted" column:** the column has the same gap one step later, and
  the comment is what people act on. The row format stays that of 0.18.2, which ignores the extra keys.
- **Only an ack in the state queued or running is ever edited.** Anything else in its place stays, trusted or
  not: a new comment below says what ferry can't confirm. Writing over it could destroy a genuine refusal.
- **Unreadable is not "nothing there".** The row stays unfinished, and the worker asks again between jobs, so
  never beside one. By then a newer result may be out: for each inventory it touches, the `not_run` ones too,
  recovery writes a status or "not run" only if nothing newer is known (`_newer`): no newer signed plan, apply
  or unlock, no later job in the history (a refusal is signed by nothing), and none that waits or runs. The
  look and the write happen under `_enqueue_mutex`, so no job can be queued in between.
- **A row closes only once the change was told.** If the code host can't take the comment now, the row stays
  open for the next try; a 4xx (locked, gone) is an answer, and closes it. On a stop, too, only a job whose
  ack took the news is closed. A job that ended while the file couldn't be written is kept in memory
  (`_unclosed`) and closed with the next job, or a minute later.
- **Bookkeeping before the post.** `Engine.apply(ran=...)` saves deferred hosts and the applied commit before
  the comment. A marker holds no per-host states, so these couldn't all be rebuilt from it afterwards. The
  applied commit goes last: catch-up runs only from a commit it finds there. If a save fails, the marker gets
  `unsaved` (the hosts catch-up may miss) and `end` is `error`, while `ok` still says how Ansible ended. The
  apply counts as not done: failing status, next inventory not started. The way out is the same apply
  again, which saves the same hosts. Retrying the save later instead would need them kept somewhere until
  then, and there is nowhere but the file that just failed.
- **A deferred host is not "unchanged"**: only an apply notes it for catch-up, so `auto_pass_unchanged`
  doesn't pass such a plan.
- **Results of 0.18.2 and earlier** name no job. They count only on the job's own ack, and end the job only
  if it named one inventory or `ferry.yaml` has one.
- **Named-project batches:** a signed `project_batch` records selected inventory/project pairs before
  credentials. Each final project result carries its identity, `job`, and the selection. Only the
  terminal result carries `end`; a stopped batch names remaining pairs in `not_run_projects`.
  Recovery accounts for every selected pair, preserves posted results, and names missing projects.
  Inventory apply statuses come from `project_gate`, not an individual project's success. Starting a
  retry invalidates older success for every selected project until its new result arrives; `unsaved`
  results never satisfy the gate. Recovery does not execute Ansible. Named refusals and no-host
  applies receive signed accounting records; these do not change legacy single-playbook behavior.
- **Not covered on the legacy single-playbook path:** a refusal and "nothing to apply" carry no marker, so their jobs are recorded as `error`;
  statuses of inventories without a result stay as the kill left them.

## No run without its row (#197)
"Nothing ran" after a restart is only as true as the last write. So `_start_ack` saves `running` first, and
a failure ends the job before statuses, checkout, locks or credentials: there is nothing to give back but
the queue place, and the change's lock from its plan stays, as after any refused apply. A row that couldn't
be written when the job was queued is written then.

**Saving and telling are separate.** An automatic plan into a branch that isn't in the last `ferry.yaml` a job
read gets no ack, because ferry may not handle that branch. `_plan_or_apply` saves it as soon as `ferry.yaml`
says it does, before the change is checked out (`Job.saved`). A change ferry doesn't handle gets no row up
front and no comment, whatever the file does.

**An UPDATE that changes no row is a failed save.** `update_job` raises then. Unfinished rows are never
pruned; `FERRY_JOB_HISTORY` bounds the finished ones.

**Plans too.** Check mode is not "nothing": tasks with `check_mode: false`, lookups and plugins run for real
with root SSH access, so "Nothing ran" would be false for them as well. It costs little, because a plan that
reaches a host needs the inventory lock, which is in the same file. `/ferry unlock` goes on: it runs nothing
against hosts, and its signed comment tells a restart what it did. Scheduled drift and catch-up have no row
to be wrong about: a restart claims nothing about them.

## The unlock of a closed change is a saved job (#196)
A close or merge is said once. So its unlock gets a row when it is queued (`reason: closed`, no new column),
and a row that is still open at startup is run, not reported: `recover_unlocks` hands them to the worker,
which takes them before its queue. A stop (`tell_waiting`) leaves the row open for the same reason.

- **An old close event is not trusted like a fresh one.** `_unlock` releases when the change can't be read, so
  that an unreachable code host can't leak a lock (#14). After a restart the change may have been reopened and
  planned, so there only "closed" or a definite "not found" releases. Else the worker asks again in a minute.
- **Not while an old run may be going.** A killed ferry leaves its playbook running in the executor, and the
  change's lock is all that keeps `ferry run` off those hosts. So nothing is released, for a restored unlock,
  a fresh close or `/ferry unlock`, before the executor was idle once since this ferry works
  (`_old_runs_over`, the same test as for a drift lock). Only then is the change read again. Without an
  executor nobody can tell: a restored unlock ends as `skipped` and keeps the lock. Its row isn't kept
  open, because `active` in `/jobs` would never be empty again, and updates wait for that. A person frees
  the lock with `/ferry unlock`, which for this works on closed changes too. A fresh close still releases
  without an executor, as before: otherwise no close ever would.
- **No lock of another change is at risk:** `release_all` deletes by holder.
- **A release that failed is tried again** (the file couldn't be written): the row stays open, and the job goes
  to the same list as those of the last run (`_left`), so its change is read again first.
- **Twice is harmless:** if ferry dies between the release and closing the row, the next start checks again.
- **Not covered:** a kill between saving the delivery and the row, a close event that arrives while ferry is
  down or stopping, and locks that were left before this version. A later plan takes those over, as before.
