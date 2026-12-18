# Concepts

This page defines the terms the rest of the documentation uses, and describes what ferry checks
before it touches a host.

ferry's code and messages say "MR" (merge request) and "PR" (pull request) for the same thing.
These pages say "change" where the code host does not matter.

- [The flow](#the-flow)
- [Plan](#plan)
- [Apply gates](#apply-gates)
- [Locks](#locks)
- [Scope](#scope)
- [Drift](#drift)
- [Busy hosts](#busy-hosts)
- [Policy checks](#policy-checks)
- [Output redaction](#output-redaction)

## The flow

```mermaid
sequenceDiagram
    participant A as Author
    participant R as Reviewer
    participant V as Code host
    participant F as ferry
    participant H as Hosts
    A->>V: open a change
    V->>F: change opened
    F->>F: policy check, scope, take the inventory lock
    F->>H: ansible-playbook --check --diff --limit SCOPE
    F->>V: plan comment with a signed plan record
    R->>V: approve the head commit
    A->>V: /ferry apply
    V->>F: comment event
    F->>V: read live state and check every apply gate
    F->>H: ansible-playbook --limit SCOPE
    F->>V: apply comment
    A->>V: merge
    V->>F: change closed
    F->>F: release the lock
```

With the GitLab CI driver the steps are the same, but the plan and apply are CI jobs instead of
webhook events. See [Drivers](drivers.md).

## Plan

A plan is `ansible-playbook --check --diff --limit <scope>` run against the change's head commit.
ferry posts the result as a comment: [the report](#the-report) (by change, outliers first), and a hidden **plan
record** (called the marker in the code).

The plan record holds the inventory, the commit, the `--limit`, whether the plan was clean, a
digest of `ferry.yaml`, and the time. Apply reads it back. It is trusted only when:

- it is the last line of a comment posted by ferry's own account, and
- under `ferry serve`, it carries a valid HMAC. The key is derived from the webhook secret, which
  neither a change nor a playbook can read.

Markers anywhere else, or in anyone else's comments, are ignored.

A plan is **clean** when Ansible exited normally and no host failed, was unreachable or was
[blocked](#busy-hosts).

### The report

A plan or apply comment answers "what does this change do to the fleet, and is that only what I
expected?" before anything else. It is organized by change, not by host:

- **Verdict**: clean or not, how many hosts change, how many distinct changes, how many are unexpected.
- **Classes**: each host belongs to a machine class (`report.classes` in [ferry.yaml](configuration.md#report),
  inventory groups, first match wins; `unclassified` otherwise). Every change shows its coverage per
  class: `compute 40/40 · storage 11/12`.
- **Expected**: the roles, hosts and groups the change's files touch ([scope](#scope)). A line in the
  pull request description replaces what ferry derives, for each key it names, and can narrow the classes:

  ```
  ferry-expect: classes=compute,storage roles=sshd
  ```

  Keys: `classes`, `roles`, `hosts`, `groups`; values are comma-separated names.
- **Unexpected**, first and worst first: failed, unreachable or blocked hosts; changes on classes
  outside `ferry-expect: classes=`; changes from roles the change didn't touch (drift, side effects);
  a host whose diff differs from its class peers; hosts that miss a change their class peers get.
  When there is nothing unexpected, one line says so: **Only what you expected: `sshd` on compute 40/40.**
- **As expected**, collapsed: each change once, by role, with its coverage and its diff. Hosts that get
  the same diff share it, so a fleet-wide change is one diff. A diff that differs only by the host's
  own name (for example a file named after the host) counts as the same, shown with `⟨host⟩`.
- **Cohorts**: hosts of a class with identical plans, `compute A=33 (2 changes) B=7 (3 changes)`.
- **Full report**: every task result of every host, the cohort and host tables and the whole scope.
  On GitHub it is a check run (`ferry plan (INVENTORY)`, conclusion neutral; the App needs
  **Checks: write**); on GitLab a project upload. The comment links it and stays under
  `report.comment_chars` (10,000 by default). If publishing fails, the comment says so and keeps the
  details itself, up to `max_comment_chars`.

A change to ferry.yaml plans every host, except under `ferry serve` when the only difference from the
default branch's ferry.yaml is `report` (display settings): then it counts as ignored.

Diffs name the file a task manages (its `dest` or `path`) instead of Ansible's temporary copy of a
template, and the "why" list counts ignored files instead of listing them.

Ansible has no plan file, so apply re-runs the playbook live with the same `--limit`. The apply
gates bound how far the hosts and the change can move in between.

### Limiting a plan

`/ferry plan --limit PATTERN` (or `ferry plan --limit` in CI) narrows a plan with an Ansible
[host pattern](https://docs.ansible.com/ansible/latest/inventory_guide/intro_patterns.html), for
example `all:!printer-2` when one host is down on purpose and would make every plan unclean.

- **Ansible resolves the pattern**, in the job's runner (the executor under `ferry serve`), against
  the change's inventory, after the plan has taken the lock. A pattern that matches no host, or none
  of the hosts the change affects, is refused and nothing runs. ferry itself only checks the
  characters: no `@` limit files, no templates, no spaces, at most 256 characters.
- **The limit is applied on top of the [scope](#scope)**, never instead of it. The plan record keeps
  the pattern and the exact `--limit` ferry built from it (the scope without the excluded hosts, or
  the remaining hosts by name).
- **Excluded hosts are listed** in the plan comment as `⏭️ excluded (limit)`, not as unreachable.
  Clean-ness is judged over the hosts that were planned.
- **`/ferry apply` takes no `--limit`.** It applies with exactly the plan's limit, because that is
  what was reviewed. To change the limit, plan again.
- **A push drops back to every host.** The automatic plan for the new head has no limit, and it is
  the plan of record until someone plans that head with `--limit` again.
- [Drift](#drift) runs ignore plan limits: they always check every host.

Check mode is not a sandbox. A plan runs the change's own playbooks with real SSH access. See the
[security model](security.md#a-plan-runs-the-changes-code).

### Selecting tasks in a plan

`/ferry plan --tags dns --skip-tags telemetry` narrows the tasks Ansible runs, independently of
`--limit` (hosts). For a fleet with unrelated drift, a change to one role can plan and apply
only that role's tasks on the hosts its scope targets. Both options also accept `--tags=LIST`
and `--skip-tags=LIST`; the GitLab CI driver uses `ferry plan --tags/--skip-tags` or
`FERRY_TAGS` / `FERRY_SKIP_TAGS`.

- Validation is shared with `ferry run`: at most 1024 characters per list, comma-separated
  ASCII names beginning with a letter, digit or underscore, followed by letters, digits,
  underscores, dots or hyphens. No empty items, whitespace, templates or leading hyphens.
  Invalid selections are refused before credentials. Order and duplicates are preserved.
- The trusted plan record includes both exact lists. **Apply takes neither option** and uses
  exactly the latest plan's selection, alongside its limit. A plan changed during the service's
  apply precheck/credential step is refused; review the new plan before retrying apply.
  Existing approval, head, config, age, scope and lock gates still apply.
- Both result comments label task selection as partial and display tags and skip-tags (including
  defaults). Job history retains the lists; they are never metric labels. A multi-inventory
  result retains each inventory's selection in the service audit log.
- Autoplans never inherit tag selection; a push plans the whole playbook again. Drift always
  checks the whole playbook, unaffected by a PR's tags. The CI driver also ignores task selectors
  in `push` and `merge_request_event` pipelines (unlike host limits); use a comment-triggered,
  terminal or manual pipeline plan for explicit task selection.
- As with `ferry run`, these are ordinary Ansible selectors, **not authorization**. Special tags
  retain their native semantics: `always` tasks normally still run unless skipped; `never` tasks
  stay excluded by default but can run when explicitly selecting `never` or another tag on that
  task. `--skip-tags` still excludes matching tasks. No additional ferry policy is imposed.
  Dynamic includes follow Ansible's tag inheritance rules; select/tag them appropriately.
  Check mode is not a sandbox and tags can skip guard tasks; credentials are not narrowed.

## Apply gates

Every gate is checked at apply time against the code host's live state. Under `ferry serve` the
gates run twice: once before any credential is minted, and again with the credentials in hand.

**The change**

- It is open, is not a draft, has no merge conflicts, and has no unresolved blocking discussions.
- The commit being applied is the change's current head.
- It targets the default branch, or a branch listed in `base_branches` in the default branch's
  `ferry.yaml`. A change retargeted after its plan is refused.
- It is up to date with its target branch (`apply.require_up_to_date`, on by default). Ansible
  applies whole roles, so a branch that predates a merged change would put hosts back to the older
  state. If the code host cannot say whether the branch is behind, the apply is refused.
- The code host reports it as mergeable. On GitHub, branch protection and rulesets must also allow
  the merge. See [Backends](backends.md#branch-protection-and-rulesets).

**The plan**

- The newest plan record for this inventory is for the head commit.
- It is clean (`apply.require_clean_plan`, on by default).
- It is younger than `apply.max_plan_age_hours` (24 by default).
- It was made under the same `ferry.yaml` (the config digest matches).
- The scope computed now equals the scope that was planned.
- No `/ferry unlock` came after it.
- The policy checks still pass.

**Approvals**

- At least `apply.min_approvals` approvals count (1 by default).
- An approval counts only if it is for the current head, or, with
  `apply.keep_approval_on_same_diff` (GitLab), for an earlier head with exactly the same diff.
- It counts only from someone who could apply the change themselves: write access on GitHub,
  Developer or higher on GitLab. On a public repository anyone can leave an approving review.
- ferry's own account never counts.
- The author's approval does not count. Neither does one from anyone who authored, committed or
  pushed commits in the change. `apply.allow_author_approval: true` turns this off, for
  single-maintainer repositories.
- If the code host cannot say who pushed, no approval counts.

**The person applying**

- They have write access (Developer or higher on GitLab).
- If `apply.allowed_users` is set, they are in it. Being listed does not replace having access.

**The lock**

- The change holds the inventory lock, or the lock is free. See [Locks](#locks).

**Several inventories**

A bare apply (no inventory named) applies each inventory in `ferry.yaml` order and stops at the
first one that is refused or does not apply cleanly. The rest are reported as not run. An inventory
whose plan of this head matched no hosts has nothing to apply: a bare apply skips it, so an empty
or stricter inventory doesn't hold up the others. With
`apply.require_inventory: true`, a bare apply is refused and each inventory must be named. An
inventory can override `allowed_users`, `min_approvals`, `run_allowed` and `auto_pass_unchanged`
for itself. See the
[configuration reference](configuration.md#inventories).

## Fewer round trips

Three `apply` switches, all off by default, take people out of steps where they add nothing. None
of them lets anything change a host that wasn't approved on that exact diff.

- **`auto_pass_unchanged`**: a plan that changes nothing has nothing to apply. When the newest plan
  of the head is clean, covers the whole change (no `--limit`, `--tags` or `--skip-tags`), reached
  at least one host, reported 0 changed and 0 failed tasks, and the head was neither behind its base
  nor moved on while it ran, ferry sets `ferry/apply: <inventory>` to success ("no changes, nothing
  to apply (auto)") and a bare `/ferry apply` skips that inventory. Nothing runs. A named
  `/ferry apply <inventory>` is checked as ever. Check mode is a prediction: a task that can't run
  in check mode is not applied either, as with any plan that isn't applied; drift on the default
  branch is where that shows.
- **`auto_rebase`** (GitLab): when a plan or apply finds the change behind its base, ferry asks
  GitLab to rebase it (`PUT /merge_requests/:iid/rebase`, the Rebase button). GitLab rebases the
  branch as it is on the server, so a commit ferry hasn't seen is never overwritten, and ferry
  never pushes. ferry posts one comment and stops that job; the rebase's push event plans the new
  head. An apply that triggered it must be run again once the new plan is in. A conflict, a draft,
  missing permission or a timeout leaves the change as it was, with the usual warning or refusal.
- **`keep_approval_on_same_diff`** (GitLab): GitLab doesn't record which commit an approval was
  for, so ferry counts one only if it was given after the head arrived. With this switch, an older
  approval also counts when the diff version that was the head at the time has the same diff as
  the current head: GitLab's `patch_id_sha` agrees and ferry's own fingerprint of every file diff
  (paths, modes, and the diff text verbatim, hunk line numbers removed) agrees. Patch-id ignores
  whitespace; the fingerprint doesn't, because whitespace is meaning in YAML. A diff GitLab
  doesn't send in full (too large, collapsed, binary) or can't be read means no approval carries
  over. The base the change lands on may differ: what it adds is the base branch's own merged
  changes.

## Locks

There is one lock per inventory. A plan that affects hosts takes it, and the change holds it until
it merges or closes. While it is held, no other change can plan or apply that inventory, so two
changes cannot interleave on the same hosts.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Free
    Free --> Held: a plan that affects hosts
    Held --> Free: the holder merges or closes
    Held --> Free: /ferry unlock
    Held --> Stale: the holder closed without releasing
    Stale --> Held: the next plan takes it over
```

While the lock is held, a request from anyone else is refused and the lock stays where it is.

**Where locks live**

| Driver | Store |
|---|---|
| `ferry serve` | A row in the service's SQLite state file (`FERRY_LOCK_DB`). Nothing is stored in the repository. |
| GitLab CI | An annotated tag `ferry-lock-<inventory>`. Tag creation is atomic on the server, and the tag message names the holder. |

**Stale locks.** When another change asks for a held lock, ferry checks whether the holder is still
open. A holder that is closed, merged or deleted (a definite 404 or 410) is stale, and the lock is
taken over. Any other error while checking (a timeout, a 5xx, a rate limit) keeps the lock and
refuses the request. Locks fail closed.

**`/ferry unlock`.** Under `ferry serve`, someone with write access can comment
`/ferry unlock [inventory]` on the change that holds a lock. The lock is released and the change's
plan stops counting: apply is refused until the change is planned again. On a change that holds no
lock, the command says so and changes nothing.

**Other holders.** Scheduled drift and [`ferry run`](run.md) take the same lock. A change cannot
take over a lock held by a run or by drift, and a run cannot take a lock held by a change.

**Losing the state file frees every lock.** Keep it on persistent storage and back it up. See
[Operations](operations.md#back-up-the-state-file).

## Scope

ferry maps the files a change touches to the hosts and groups they affect. The result becomes
`--limit`. Rules, first match wins per file:

| Changed file | Affects |
|---|---|
| Matches `scope.ignore` (docs, CI files, tests) | nothing |
| `<inventory>/host_vars/<host>` | that host |
| `<inventory>/group_vars/<group>` | that group (`all` means every host) |
| `roles/<role>/...` | the hosts of every play that uses the role, directly, through `include_role` or `import_role`, or through role dependencies |
| A playbook imported from the main playbook | that playbook's hosts (the main playbook itself means every host) |
| Anything else (inventory files, `ansible.cfg`, `requirements.yml`, `ferry.yaml`, plugins) | every host |

Scope over-approximates. A play with a complex host pattern (`a:&b`, `!c`, globs, templates)
widens to every host instead of risking a plan that covers less than the apply.

The plan then asks Ansible which hosts those patterns reach in its inventory (each pattern on its
own, with Ansible's own parser, in the runner). If they reach none, the inventory is out of scope:
for example a base play on `all:!puppet_era` and an inventory whose hosts are all `puppet_era`. The
plan says "no hosts" and its apply status is `nothing to apply`. If they reach any
host, the plan covers every host as before. If Ansible can't resolve them (a broken inventory, a
templated pattern), the plan covers every host and says so.

A change that affects no host gets a plan comment that says so, and applies as a no-op. It takes no
lock and waits on nobody's: `ferry serve` takes an inventory's lock before credentials only when the
plan reaches a host there (it resolves play patterns first, which needs no credential). A no-host
plan gives back a lock its change held from an earlier plan. If a later push reaches hosts, that plan
takes the lock as usual (#123).

To see what a set of files maps to:

```bash
ferry scope roles/chrony/tasks/main.yml inventory/host_vars/web1.yml
```

## Drift

A drift run is check mode over every host of an inventory at the default branch. ferry then writes
one file, `ansible_drift.prom`, into each host's node_exporter textfile directory. That is its only
write during a drift run. Unreachable and blocked hosts are skipped, so their file goes stale,
which is the signal that the check did not run there.

| Metric | Meaning |
|---|---|
| `ansible_drift_last_run_timestamp_seconds` | When the last drift check finished on this host |
| `ansible_drift_changed_tasks` | Tasks check mode says would change (0 means the host matches the default branch) |
| `ansible_drift_failed_tasks` | Tasks that failed during the check (the check itself is broken) |
| `ansible_drift_info{commit}` | The commit the host was compared against |

Every series carries an `inventory` label. The run also writes `drift.json` and `drift.prom`
locally, with all hosts in one file, for CI artifacts.

ferry alerts on drift. It does not remediate: there is no automatic apply of the default branch.

Under `ferry serve`, drift runs every `FERRY_DRIFT_INTERVAL_HOURS` and takes each inventory's lock
first. An inventory that is locked is skipped and recorded as such. Under CI, schedule
`ferry drift` on the default branch. Settings are in the
[configuration reference](configuration.md#drift).

## Busy hosts

Some hosts must not be touched at certain times. A guard task in your playbooks can refuse by
failing with a message that starts with `guard.busy_marker` (`FERRY_HOST_BUSY` by default):

```yaml
- name: Refuse while a job is running
  ansible.builtin.fail:
    msg: "FERRY_HOST_BUSY: job in progress"
  when: host_is_busy | bool
```

ferry reports that host as **blocked**, not failed:

- A plan with a blocked host is not clean, so it cannot be applied.
- An apply that meets a newly busy host leaves it alone and reports it blocked. The other hosts
  proceed.
- Drift does not write to a blocked host.

## Policy checks

`ferry policy` runs static checks over the playbooks and roles. Plan and apply run them first and
refuse if any fail:

- `check_mode: false` outside the paths in `policy.check_mode_false_allow`. Such tasks run for real
  during a plan.
- Any line matching `policy.deny_patterns`. The defaults deny `pipe` lookups and the `reboot`
  module.

The policy is a lint that makes honest mistakes loud. It is not a security boundary. A lookup
plugin shipped in the repository still runs on the controller during a plan.

## Output redaction

Everything ferry posts passes through a redactor:

- Results of `no_log` tasks arrive censored by Ansible. ferry also drops their diff and message.
- Diffs of files matching `redact.sensitive_paths` (shadow files, keys) are replaced by "changed".
- Values of credential-looking environment variables are masked, along with any listed in
  `redact.env_vars`.
- Built-in patterns mask PEM private keys, Vault, GitLab, Slack and AWS tokens, crypt hashes, and
  `password=...` style assignments. Add your own in `redact.patterns`.
- Under `ferry serve`, the job's own credentials and the vault password are masked too.

Redaction is a safety net. The contract is still: put `no_log: true` on any task that handles a
secret.
