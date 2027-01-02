# Security model

This page describes what ferry trusts, what it defends against, and where its limits are. It links
the issue behind each decision, so the reasoning can be checked.

- [What is at stake](#what-is-at-stake)
- [The trust model](#the-trust-model)
- [Trust boundaries](#trust-boundaries)
- [A plan runs the change's code](#a-plan-runs-the-changes-code)
- [Threats and defences](#threats-and-defences)
- [Fail-closed rules](#fail-closed-rules)
- [Secrets handling](#secrets-handling)
- [Known limits](#known-limits)

## What is at stake

ferry holds, or can mint, SSH access to every host in the inventory, usually as root. It also
handles the ansible-vault password. A plan or apply runs code from a pull request with those
credentials. The design goal is that nobody gets that access by a route that skips review.

## The trust model

ferry follows the Atlantis model. The service is trusted, and people with write access to the
config repository are trusted to the extent the review rules allow.

| Actor | Trusted to |
|---|---|
| The service operator | Configure ferry, hold its secrets, flip the switches |
| The default branch | Define the rules: `ferry.yaml` is read from it, never from a change |
| A user with write access | Have their changes planned automatically. Apply a change that someone else approved. |
| A user without write access | Nothing automatic. Their change waits for `/ferry plan` from a writer. |
| An approver | Vouch for one specific head commit, if they have write access and did not contribute to the change |
| An operator with a run identity | Use the inventory credentials they are allowed, directly. See [`ferry run`](run.md). |
| The code host | Report state truthfully, and authenticate webhooks |

Two things are **not** trusted:

- **The contents of a change**, until someone with write access has vouched for that exact commit.
- **Playbook code at run time**, with respect to the service's own secrets. That is what the
  executor is for.

The model has the same consequence as in Atlantis: someone with write access can get code run on
the hosts in check mode without a second person, because their changes are planned automatically.
An apply always needs an approval from someone else (unless `allow_author_approval` is set).

## Trust boundaries

```mermaid
flowchart LR
    PR["Change: playbooks and roles"]
    MAIN["Default branch: ferry.yaml"]
    subgraph svc ["Service container"]
        S["ferry serve"]
        SEC["App key or token, webhook secret, workload identity, state file"]
    end
    subgraph exe ["Executor container"]
        X["ferry executor"]
        JOB["Job SSH certificate and vault password"]
    end
    BAO["OpenBao"]
    H["Managed hosts"]
    MAIN -->|rules| S
    PR -->|code to run| X
    S -->|"per-job login"| BAO
    BAO -->|"short certificate"| S
    S -->|"job credentials over a Unix socket"| X
    X -->|SSH| H
```

The change's code runs in the executor container. The service's secrets are not mounted there.

## A plan runs the change's code

Check mode limits what tasks do. It does not limit what the controller runs. During a plan, these
execute for real:

- tasks with `check_mode: false`,
- lookups and filters, which run on the controller,
- plugins and modules shipped in the repository,
- `delegate_to: localhost` tasks.

`ferry policy` flags the obvious cases. It is a lint, not a sandbox: a lookup plugin in the
repository gets past it. The real controls are the plan rule (who gets planned automatically) and
the executor (what a running playbook can reach).

**In CI-only mode** neither control exists. Anyone who can push a branch can change
`.gitlab-ci.yml` and `ferry.yaml` on it, so the runner's credential is only as safe as push access.
Use the CI driver for single-owner repositories. For a team, run `ferry serve`.

## Threats and defences

### A change tries to alter its own rules

- `ferry.yaml` is read from the default branch. Only playbooks come from the change.
- Service settings (switches, own-check names, the plan rule) come from the service's environment
  and files, never from the repository.
- Only changes into the default branch, or a branch listed in the default branch's `base_branches`,
  are handled. A change cannot allow its own base, and one retargeted after its plan is refused
  ([#22](https://github.com/jfryman/ferry/issues/22)).

### An unreviewed commit gets applied

- Apply requires the plan record to match the head commit, and the run to be for the head commit.
- **Head-aware approvals.** An approval counts only for the current head. On GitHub that is the
  review's commit. GitHub itself can move an approval to a new head: seen after a rebase and after
  merges of the base branch, each with an unchanged pull request diff. ferry then counts it, although nobody
  approved again on top of the new base. The plan still has to be for the new head. GitLab
  does not record a commit, so ferry compares the approval time with the time
  the head arrived, and counts nothing if it cannot tell
  ([#61](https://github.com/jfryman/ferry/issues/61) confirms the behaviour after a rebase).
  `apply.keep_approval_on_same_diff` (GitLab, off by default) relaxes this for one case only: an
  earlier head whose diff is identical, by GitLab's patch-id **and** a verbatim fingerprint of every
  file diff (whitespace counts). What was approved is then exactly what the change adds; only the
  base under it moved, and the base's own changes went through their own review. Any doubt (a diff
  GitLab doesn't send in full, an unreadable version) counts nothing.
- `apply.auto_rebase` (GitLab) uses GitLab's rebase API: the server rebases what it has, ferry
  never pushes, so it can't overwrite commits it hasn't seen. A rebase is a push: the new head is
  planned again and every apply gate applies to it.
- `apply.auto_pass_unchanged` never runs anything: it marks an inventory's apply status green when
  a whole-change, clean plan of the current head changed nothing. Applying a plan that changes
  something still needs every gate above.
- Approvals count only from users who could apply themselves, and never from ferry's own account.
  On a public repository, anyone can leave an approving review.
- Approvals from anyone who authored, committed or pushed part of the change do not count
  ([#25](https://github.com/jfryman/ferry/issues/25)).
- **Comments are pinned to the commit they were written about.** `/ferry plan` on someone else's
  change is the vouching step, so it must run what the commenter read, not whatever the head is
  when the worker starts ([#12](https://github.com/jfryman/ferry/issues/12)). Commit dates are not
  used for this, since the author sets them.
- GitHub's own branch protection and rulesets must also allow the merge.

### A stale branch reverts merged work

Ansible applies whole roles. A branch that predates a merged change would put hosts back. Apply
refuses a change that is behind its base ([#23](https://github.com/jfryman/ferry/issues/23)).

### Two changes interleave on the same hosts

The inventory lock is held from plan until merge or close. **Lock checks fail closed**: an API
error while checking the holder keeps the lock instead of giving it away
([#21](https://github.com/jfryman/ferry/issues/21)). Commands on closed or merged changes are
refused, since such a change would never release a lock it took.

### A playbook steals the service's secrets

With the executor, playbooks run as another user in another container that mounts none of the
service's secrets and receives none of its environment. The job's OpenBao token is revoked before
any playbook runs. `ansible-galaxy` runs there too, with a minimal environment
([#26](https://github.com/jfryman/ferry/issues/26)). The executor refuses to start if it can read
a path listed in `FERRY_EXECUTOR_MUST_NOT_READ`, or if it runs as root.

### Forged or replayed webhooks

- Deliveries are authenticated (HMAC on GitHub, secret token on GitLab) before anything else.
- Replays are caught by delivery id **and** by a digest of the body, kept for 7 days across
  restarts, because the delivery id is not signed
  ([#11](https://github.com/jfryman/ferry/issues/11)).
- Comment commands are also deduplicated on the comment id
  ([#37](https://github.com/jfryman/ferry/issues/37)).
- Events older than 10 minutes by their own timestamps are refused, close events included.
- Body size, read timeouts, connection count and queue length are all bounded
  ([#15](https://github.com/jfryman/ferry/issues/15)).

### Forged plan records and comment injection

The plan record must be the last line of a comment by ferry's own account, and under `ferry serve`
it carries an HMAC. Text that comes from the change or from hosts is escaped before it is posted,
and comment size is bounded ([#24](https://github.com/jfryman/ferry/issues/24)).

ferry edits its own ack comments into results ([#89](https://github.com/jfryman/ferry/issues/89)).
An edited comment keeps its place in the list, and the apply gates take the newest record by
place, so ferry keeps the acks in the order the jobs run, and a job queued before a result that had
to go to a new comment writes a new comment too. Someone who can edit ferry's comments (a GitHub
repository admin) can't forge a record: the HMAC still has to match. Acks carry no record.

### Unauthorized users spend credentials

Write access is checked in the webhook handler, before a job exists. All apply gates run before
any credential is minted, so a refused apply costs no OpenBao login and no certificate
([#13](https://github.com/jfryman/ferry/issues/13)).

A plan that fails the static policy check is refused the same way, before inventory locks and
before credentials ([#84](https://github.com/jfryman/ferry/issues/84)). A free inventory stays
free. A lock already held by this change, by another change, or by a holder the code host no
longer has is left as it is. The refusal comment and `ferry/plan` status are still posted.

### An attacker impersonates a host

SSH host keys are checked by default in the image. Without that, anything answering on a host's
address would receive an apply's payload, including vault-decrypted values.

### A writer's account is compromised

The switches stop applies, or automatic plans, at once and without a restart. See
[Operations](operations.md#freeze-applies).

## Fail-closed rules

When ferry cannot determine something, it refuses. This is a rule, and changes must keep it.

| Cannot determine | Result |
|---|---|
| Whether a lock holder is still open (any error except 404 or 410) | The lock is kept and the request refused |
| Whether the change is behind its base | Apply refused |
| Who pushed to the change | No approval counts |
| When an approval was given, on GitLab without `approved_at` and without reset-on-push | No approval counts |
| GitHub's merge state (`unknown`), or GitLab's (`unchecked`, `checking`, `preparing`) | Apply refused |
| A branch protection rule source (missing permission, API error, more than 100 checks) | Apply refused, naming the permission |
| When the commented head arrived | Command refused, suggesting `--sha` |
| An event's timestamp | Event refused |
| The switch directory | Counts as switched off |
| The identity issuer's keys, with nothing cached within the hour | Run refused |
| Whether an old drift run is gone after a restart, without an executor | The drift lock is kept |
| Whether the state file took the note that a plan or apply runs | The job doesn't start |
| Whether the state file took the hosts an apply leaves for catch-up | The apply status is a failure, and the next inventory doesn't start |
| What a job had posted before a restart | Its comments and its unfinished record are left as they are, and read again later |
| Whether a change that was closed before a restart is still closed | Its locks are kept, and ferry asks again |
| Whether a run from before a restart is still going | An unlock waits until the executor is idle; without an executor, the lock of a change closed before the restart stays until someone frees it. A new plan or catch-up can still take over a closed change's lock |

## Secrets handling

- Tokens reach git only through `http.extraHeader` in the environment. They are never in a URL, in
  argv or in `.git/config`.
- Per-job credentials live in a 0700 temporary directory that is removed when the job ends.
- Each job has its own SSH ControlPath, so no job reuses another job's authenticated connection.
- The state file holds no tokens or passwords.
- `/healthz`, `/metrics` and `/jobs` return no error text. Metric label values come from fixed
  sets, so no username, branch, commit or URL can appear in them. The `cause` of a refused or failed job in
  `/jobs` comes from a [fixed set](operations.md#why-a-job-was-refused-or-failed) too.
- Everything posted to a change passes the [redactor](concepts.md#output-redaction), including the
  error path.
- The identity token command's output and the service's error bodies are never echoed by the CLI.
- An operator's name and subject are never posted to the code host. A change blocked by an operator
  run sees only the run id ([#57](https://github.com/jfryman/ferry/issues/57)).
- **Few task arguments are recorded.** For a changed task, the comment, the audit page and the stored events name
  what it was asked to do, such as a download's URL and target. Ferry's callback picks these from a fixed list of
  modules and arguments, inside the Ansible process. No other argument is written. A URL loses its user part, its
  query and its fragment, and an argument is left out when it isn't clear that it is free of those. For a URL that a task calls (`uri`) only
  the host is shown, for a command only the name of an ordinary program. `no_log` tasks and items show nothing.
  Ferry can't tell that a listed argument, such as a path or a service name, holds a secret: use `no_log` on such a task.
- **A changed task's own message stays on the audit page.** It isn't in the comment, because it can hold any value.

## Partial task plans

`-p`/`--playbook NAME` on plan or apply selects only a named project in `playbooks`, which
`ferry serve` reads from the default branch. It cannot choose an arbitrary path or inventory.
The playbook's content comes from the change, like the default playbook's, so the same review and apply
gates cover it. Each project has an independently computed scope and signed plan identity.
Bare apply selects every affected automatic project, but selects affected `autoplan: false`
projects only with a trusted current-head plan. Omitted manual projects are listed with explicit
plan commands; inventory apply status stays closed until every affected project is complete.
Selection is not validation: batch apply prechecks configuration, scope, plan age, applicability
and all other gates for every selected project before executing the first. Projects share inventory
locks; an empty sibling cannot release a lock used by another project.

Explicit plan commands may select `--tags` and `--skip-tags`, validated before credentials using
`ferry run`'s bounded list rules. The trusted (HMAC-signed under serve) plan record binds the
exact selections; apply accepts no override. The service compares the plan again after its
credential precheck and refuses if it changed. Existing approvals and other apply gates are
unchanged. Comments disclose partial selection; audit records retain it, never metric labels.
Tags are intent, not a sandbox or credential boundary: ordinary Ansible `always` / `never`
semantics apply, and a writer can skip guard tasks. See [task selection](concepts.md#selecting-tasks-in-a-plan).

## Known limits

- A play that reads another role’s files by path is not planned when only those files change.
  See [scope rules](concepts.md#scope).
- **Check mode is not a sandbox.** See above.
- **The playbook can read its own job's credentials.** The SSH key, certificate and vault password
  are needed by the run. Keep certificate TTLs short and principals narrow.
- **A certificate outlives its job.** Revoking the job's token does not revoke the certificate.
- **`ferry run` certificates are not scoped to the locked inventory**, and cannot be revoked. See
  [`ferry run` limits](run.md#limits-you-should-know) and
  [#53](https://github.com/jfryman/ferry/issues/53).
- **`run_allowed` mixes subjects and group names** in one list
  ([#56](https://github.com/jfryman/ferry/issues/56)).
- **GitHub checks are matched by name.** See [Backends](backends.md#branch-protection-and-rulesets).
- **The unauthenticated endpoints rely on network placement.** Keep `/healthz`, `/metrics` and
  `/jobs` off public routes.
- **One instance.** The lock store is a single SQLite file. Losing it frees every lock.
- **No tamper-evident audit trail yet.** `/jobs` keeps the newest `FERRY_JOB_HISTORY` jobs, without
  refusal reasons. Plan details are in the change's comments, the commit statuses and the service
  log. Nothing links an apply to the plan it consumed except the commit. [RFC 0001](rfcs/0001-audit-trail.md)
  proposes a hash-chained audit log and an authenticated API to query it
  ([contract](api/audit.openapi.yaml)). It is a proposal, not implemented.
- **Redaction is pattern-based.** It cannot recognise a transformed secret. Use `no_log`.
- **Audit pages trust a proxy header.** Anyone who can reach the audit listener without the proxy
  can set it. Use `FERRY_AUDIT_PORT` and let only the proxy reach that port. Someone with write
  access to the audit file can drop its triggers; the hash, the seal and the signed comment marker
  make a change visible, they don't prevent it. See [audit pages](audit.md). A job's page
  (`/runs/job/<id>`) is behind the same check. It shows the reason that the change's comment gives, through
  the same redaction, and of other jobs only their number.

## Repository-managed host trust

`ssh.known_hosts` is read from the trusted default-branch checkout alongside `ferry.yaml`,
never from the change head. Its relative path cannot escape the checkout, including through
symlinks. A missing or empty configured file refuses before OpenBao login/signing. Service
and executor runs use that file without copying anything into `/etc/ssh`; operator runs get
an exact snapshot from the service over the authenticated API and a per-run local file.
Pinned public host keys and OpenSSH `@cert-authority` host-CA entries are both supported.
With pins configured, strict checking uses only that file; global known-hosts are disabled.
The lab `--no-host-key-checking` flag conflicts with configured pins, never weakens them.
Repository Ansible code is still trusted to execute (and can override connection variables);
this does not sandbox playbooks or narrow an issued SSH certificate's authority.
