# Concepts

Only named projects accept extra variables, declared with the project-level
[`extra_vars` allowlist](configuration.md#allowed-extra-variables).
This is a data boundary, not a credential boundary: variables must never contain
secrets. Text `NAME=VALUE` remains text; typed values require JSON. Template
markers are refused recursively, including object keys. No file references are
accepted. The total data limit is 4096 bytes, with at most 20 levels of nesting.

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

### Named playbook projects

`playbooks` in `ferry.yaml` defines ordered, Atlantis-style projects with a stable `name` and a
repository-relative `path`. A project may bind to one inventory and may set `autoplan: false`.
Use the [configuration example](configuration.md#ferryyaml), including the default playbook as a
project. Legacy `playbook`-only configuration keeps the 0.18.2 config digest; adding this feature
alone does not invalidate those plans. Switching to or changing named-project configuration
requires a new plan. Import-path normalization also applies in single-playbook mode: a changed
imported playbook reached through `..` now targets its own plays' hosts, not every host.

- `/ferry plan -p users` (or `--playbook users`) plans that project. `/ferry apply -p users`
  applies only its reviewed plan. Selection uses the name, never an arbitrary path. Without a host
  limit, it covers all hosts in that project's change-derived scope, not just a sample.
- Bare and automatic plans discover affected projects with `autoplan: true`. Each gets a separate
  signed marker and independently computed scope. Files in another configured playbook's import
  graph do not widen this project's scope unless they are also in this project's graph. This
  exclusion is disabled if any configured import graph, including the current project's, has a
  templated, missing or outside-repository path. Shared roles and inventory variables can affect
  several projects. Planning continues after a project fails; the batch still reports failure
  (and the CLI exits nonzero). The inventory plan status includes failed current-head sibling
  plans, including manual projects.
- Affected projects with `autoplan: false` are named in a notice with commands such as
  `/ferry plan lab -p replica`. They are not silently ignored: the inventory's merge gate stays
  closed until they have been planned and applied, or have a qualifying nothing-to-apply plan.
- Plan notices identify changed roles unused by any listed project on that inventory. Under
  `ferry serve`, they also identify projects added by the change but absent from the trusted
  default-branch configuration; those projects cannot be planned until their configuration is
  merged into the default branch.
- Plans are indexed by inventory **and project**. Replanning `users` preserves `site`'s plan;
  apply still verifies each project's SHA, configuration, scope, age and live gates.
- Bare apply selects every affected `autoplan: true` project, even if its plan is missing or stale.
  It selects affected `autoplan: false` projects only when they have a trusted plan for the current
  head. Omitted manual projects are listed with explicit plan commands and keep the aggregate gate
  closed. Selection alone does not validate a plan: configuration, scope, age and applicability
  are checked with all other apply gates before any selected apply runs. Any refusal prevents
  the batch from starting. Execution follows `playbooks` YAML order across inventories, visiting
  each project's inventories in inventory YAML order, and stops on the first failure. Later
  projects are reported as not run. There is no automatic rollback.
- `ferry/apply: <inventory>` is an **aggregate** merge gate. One project's successful apply cannot
  turn it green while an affected sibling is missing or unapplied. A current clean no-host/noop
  plan counts as nothing to apply; `apply.auto_pass_unchanged` also permits a qualifying unchanged
  whole-project plan. Replanning a project makes its previous apply insufficient for that new plan.
  Every named apply attempt first posts a durable signed start record. An interrupted retry cannot
  reuse an older success; only a later clean result for the exact current plan reopens the gate.
  Gate evaluation uses the changed-file list captured at batch start, so later file-list changes
  cannot hide an affected project. The gate cannot succeed if the change's head has moved.
- Projects share the inventory lock. It remains held after apply until close, merge or explicit
  unlock; a no-host sibling plan cannot release a lock used by another project's plan or apply.
- Drift checks every project bound to the inventory in YAML order, except projects with
  `drift: false`. `autoplan: false` does not disable drift. Named projects are **not deferred-host/catch-up tracked**;
  a default-playbook catch-up must not execute different code for a named project's deferred hosts.
  Apply comments name skipped or deferred hosts, which keep that project/inventory incomplete
  across pushes and replans. See [deferred-host recovery](#deferred-hosts) below
  for full-run requirements and when an apply retry can complete it.
  Migrating to named projects retires pending legacy catch-ups without running them; plan those hosts explicitly.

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

A bare apply (no inventory named) visits inventories in `ferry.yaml` order for a legacy playbook.
Named-project mode follows project YAML order across inventories; it prechecks all selected
projects before running any and then stops on the first execution failure. In legacy mode, it stops at the first inventory that is refused or does not apply cleanly.
The rest are reported as not run. An inventory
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
  of the head is clean, covers the whole project (no `--limit`, `--tags` or `--skip-tags`), reached
  at least one host, reported 0 changed and 0 failed tasks and no deferred hosts, and the head was neither behind its base
  nor moved on while it ran, ferry counts that project as nothing to apply ("no changes, nothing
  to apply (auto)") and a bare `/ferry apply` skips it. The inventory status succeeds only when
  every affected project is complete. Nothing runs. A named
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

### All-host projects

A named project can set [`scope: all`](configuration.md#named-projects) when its plays depend on
facts from other project hosts. A reaching PR change plans and applies its plays without a host
limit. A changed replica file can therefore run the primary play that sets facts before the
replica play uses them. Expected/not-from-this-change differences still follow changed files;
the plan explains why the other hosts are included.

Ansible matches changed host/group variables to the project's play hosts, including nested groups
and exclusions. Variables known to be disjoint get a no-host plan. Unknown inventory membership
and unresolved graphs count as reaching the project. Recognized static `add_host`/`group_by` tasks
also count as reaching the project; this is not general runtime dependency discovery. Ignored
files, unused roles and other projects' playbooks keep their existing exclusions.

Outside-play `hostvars` dependencies are not discovered, as with existing scope: changing only
`host_vars/web-1.yml` does not reach a db play reading `hostvars['web-1'].setting` when web-1 is
outside its targets. Change another file reaching db too.

PR plans refuse `--limit` for an all-host project. A bare limited plan is refused if an automatically
selected configured project uses it; name an ordinary sibling explicitly to limit that sibling.
Under `ferry serve`, refusal precedes the change checkout and host credentials. Separately
authorized operator [`ferry run`](run.md) commands remain limitable: they are not a change's plan.
Tags still select tasks; required cross-host fact setters need `always` and must not be skipped.

**When the change reaches such a project, only a plan and apply of all its hosts complete it.** A task filter can
leave out whole hosts without a sign, so ferry records at the start of each play which hosts it targets and which
filter Ansible uses. The gates then hold to this:

- A plan with `--tags` or `--skip-tags` can be applied, but it completes nothing. Plan and apply once more without
  them before merging. The same goes for a filter in `ansible.cfg` (`[tags]` `run` or `skip`) or in
  `ANSIBLE_RUN_TAGS`/`ANSIBLE_SKIP_TAGS`. ferry doesn't override those, so a repository that sets one can't complete
  an all-host project. Use the `never` tag on the tasks instead.
- The apply has to target the same hosts as its plan, all plays taken together. A dynamic inventory that answers
  differently, or hosts added during the run (`add_host`) that differ, need a new plan and apply.
- "Nothing to apply" takes proof: no play had a host, or (with `auto_pass_unchanged`) every targeted host reported
  and none changes. A host without any result in the plan, for example because its only play ends early in check
  mode, means that the project needs a real apply.
- Without that record the gates stay closed. That's the case for a play of more than 5,000 hosts.

The record has its limits:

- It's one list of hosts for the whole run, not one per play, and it doesn't say what a play did on them. A play
  that ends early only in the real apply (`meta: end_play` or `end_host` with `when: not ansible_check_mode`)
  still counts as applied to its hosts. So does a host that `group_by` puts into another play than in the plan.
- `auto_pass_unchanged` trusts check mode, as in every project. With a first play that reports on every host,
  such as the guards below, a later play that does nothing in check mode isn't noticed. Leave
  `auto_pass_unchanged` off for a playbook with such a play.
- A plan that finds that the change reaches no host of the project completes it, and there is nothing to apply. That
  answer is as old as the plan. If a dynamic inventory adds the changed host to the project later, plan again.

A plan with any deferred host cannot apply: re-plan once every host is free. Named projects have
no single-host catch-up.

Put read-only guards for every project host in an initial play with `any_errors_fatal: true`,
before any configuration work, using normal linear execution. Do not skip, ignore or rescue their
failures. A first play without a global abort still lets healthy peers continue after another
host defers. For example, `read_only_guards` inspects state and fails (or sets `ferry_defer` then
fails) when any host is unsafe:

```yaml
- name: Read-only guards for every project host
  hosts: primary:replica
  gather_facts: false
  strategy: linear
  any_errors_fatal: true
  roles:
    - role: read_only_guards
      tags: [always]
- name: Configuration after every guard passed
  hosts: primary:replica
  roles: [database]
```

Conditions can change after the guard. ferry closes the gate on apply-time deferral, but cannot
roll back work or guarantee distributed all-or-nothing execution.

With `autoplan: false`, an unrelated host file can still appear under “manual playbooks affected”
and keep the gate pending. Plan the project by name: all-host scope writes a no-host plan;
ordinary scope runs a host-limited plan reaching zero hosts. The clean zero-host plan satisfies
that project's inventory apply gate.

Enabling `scope: all` changes the config digest and requires a fresh plan. With it absent, existing
behavior, digests and records are unchanged. Before downgrading to 0.23.0, remove the key and
re-plan: that version rejects the unknown key. No state migration is needed.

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
Import paths are normalized with `posixpath.normpath` before changed-file matching. In both named
and legacy single-playbook mode, a changed imported playbook reached through `..` targets that
playbook's own plays' hosts rather than every host.

For named projects, a file in another configured playbook's `import_playbook` graph does not
widen this project's scope unless it is also in this project's graph. This foreign-file exclusion
is used only when every configured import graph, including the current project's, resolves
without templated, missing or outside-repository paths. Otherwise exclusion is disabled and the
ordinary scope rules apply. The role, host-variable, group-variable and unknown-file rules above
are unchanged. An unknown file outside every configured playbook's import graph means every host.

A play that reads another role’s files by path is not planned when only those files change.

The plan then asks Ansible which hosts those patterns reach in its inventory (each pattern on its
own, with Ansible's own parser, in the runner). If they reach none, the inventory is out of scope:
for example a base play on `all:!puppet_era` and an inventory whose hosts are all `puppet_era`. The
plan says "no hosts" and its apply status is `nothing to apply`. If they reach any
host, the plan covers every host as before. If Ansible can't resolve them (a broken inventory, a
templated pattern), the plan covers every host and says so.

A change that affects no host gets a plan comment that says so, and applies as a no-op. It takes no
lock and waits on nobody's: `ferry serve` takes an inventory's lock before credentials only when the
plan reaches a host there (it resolves play patterns first, which needs no credential). A no-host
plan can give back a lock its change held from an earlier plan, but only if no apply or signed
apply-start record exists for that inventory and no sibling has a current nonempty plan. These
rules apply to both service and CI plan batches. A failed or interrupted apply therefore keeps
the lock until close, merge or explicit unlock. If a later push reaches hosts, that plan takes
the lock as usual (#123).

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

With `playbooks:`, every series also has `playbook="NAME"`, including the last-run timestamp.
Every enabled bound project runs in file order; `playbooks[].drift: false` opts out independently
of `autoplan`. Service drift holds one inventory lock from before credentials through reporting;
CLI drift remains credential-free and lock-free. Legacy output and return values are unchanged.

One final report merges a host's projects into one file. Ansible `--list-hosts` discovers targets;
failed discovery contributes only observed check-result aliases. A literal-name gate precedes the
pre-role and every host-side task, even if Ansible expands an alias as a pattern. Blocked/deferred
hosts and hosts unreachable in every check are excluded. An empty eligible set invokes no report.
Removed/disabled/non-target series are pruned only on hosts still targeted by an enabled project.
A host no project targets is never contacted for cleanup: its file stays stale until an **operator
removes the old file**.

Successful host checks advance time. A host with a failed task keeps its old time, but changed,
failed and commit samples are new, so failure-count alerts still work. A target without a result
keeps everything unless the run ended by itself with rc 0: then it is a checked zero-change target
(empty/meta-only plays). Cutoff, unreachable and busy/deferred results keep all old samples.
Known never-checked targets use time **0**. Unknown coverage fails the job without inventing host
membership; alert on recent failed **or errored** drift jobs as well as host staleness
([examples](operations.md)). Busy/deferred hosts are `not_checked`, not failed jobs.

The previous file is untrusted. Only four unique exact samples for an enabled project are accepted;
malformed/duplicate sets or files over 1 MiB supply no trusted set. No new per-host state is stored
in ferry. `drift.json` groups outcomes by `playbooks`; jobs, pages and audit records name projects.
A runner that never started remains `not_started`, not `cut_off`.

Each enabled project adds discovery and check invocations. A final report runs only when reporting
is enabled and at least one host is eligible. `FERRY_JOB_TIMEOUT_MINUTES` is per invocation; one
credential bundle per inventory must cover their sum and is not renewed between projects. S3
renews ownership independently (every ten seconds), checked before discovery, checks and reporting.
The lock is released on ordinary returns and exceptions while this process still owns state;
crashes and ownership loss use the existing recovery/blocking rules. Added audit records and job
rows shorten bounded histories; see [record volume](audit.md#drift-record-volume).

**Limits:** as in legacy mode, a healthy host with a result can get a new time after `end_play` or
another host's `any_errors_fatal` stops later tasks; this is not per-task completion evidence.
A machine with two names in the inventory has one file, and the name that reports last drops the
other's projects from it without a sign. Give each name its own file with
`textfile_name: "ansible_drift_{{ inventory_hostname }}.prom"`, and remove the old file once.
The combined artifact's run timestamp means process completion, not per-host successful freshness.
Drift alerts; it never automatically applies the default branch. Under `ferry serve`, it runs every
`FERRY_DRIFT_INTERVAL_HOURS`, skipping locked inventories. Under CI, schedule `ferry drift` on the
default branch. Remove explicit project `drift` keys before downgrading to 0.23.0; plan digests stay
valid when participation alone changes. See the [configuration reference](configuration.md#drift).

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

## Deferred hosts

A blocked host stops the whole apply. Often that's more than you want: a printer mid-print should be
left alone, but the rest of the fleet can take the change now and the printer can catch up later. A
guard **defers** a host by setting one host fact and then failing:

```yaml
- name: Collect defer reasons
  ansible.builtin.set_fact:
    ferry_defer: {reasons: ["printing benchy.gcode"], until: "2026-12-19T03:10:00Z"}
- name: Defer
  ansible.builtin.fail:
    msg: "FERRY_HOST_BUSY: printing benchy.gcode"   # an older ferry still shows it blocked
```

The contract (the fact's name is `guard.defer_fact`, default `ferry_defer`):

```json
{"reasons": ["non-empty string", "..."], "until": "YYYY-MM-DDTHH:MM:SSZ"}
```

- `reasons`: one or more non-empty strings, shown as given (redacted, escaped, never interpreted).
  Duplicates are dropped; at most 20 are kept.
- `until`: optional, when the host expects to be free. Send UTC with `Z`; ferry also accepts other
  ISO-8601 offsets and normalises them to UTC, and a time without an offset is taken as UTC. Missing or
  unreadable means "no ETA".
- ferry reads the fact only from a host that then **fails**. A fact on a host that didn't fail is
  ignored. Anything else (not a mapping, no or empty `reasons`, a reason that isn't a non-empty
  string) is not a defer: the failure counts as it would without the fact (failed, or blocked when
  its message starts with the busy marker).
- ferry reads only this fact from the task results, never other facts.

What ferry does with a deferred host:

Named-project plans and applies report and skip deferred hosts, but do not add them to catch-up
tracking. An apply that reports skipped or deferred hosts keeps that project/inventory incomplete
and the aggregate inventory merge gate closed, even if the other hosts apply cleanly. This
incomplete state is derived from trusted signed comments across all heads of the change, not just
its current head. A push, new plan, narrowed plan or narrowed apply does not clear it.

Clear that state **before merging** with either a full successful apply with no skipped or deferred
hosts, or a full nondeferred plan that qualifies as nothing to apply under the existing no-host,
noop or `apply.auto_pass_unchanged` rules. Full means the plan has no user `--limit`, `--tags` or
`--skip-tags`; any apply must also be unnarrowed. A limit computed from the change's scope still
counts as full. Without an earlier deferral, explicit-limit completion behavior is unchanged.

The apply comment names the hosts to revisit. If the **plan** deferred them, its apply limit excludes
them: make a new full plan once they are free, then apply it if needed. If they deferred **during
apply**, a full retry rechecks live host state: apply it again once they are free, or plan it again.
Both recovery paths require no user `--limit`, `--tags` or `--skip-tags`.

The catch-up behavior below applies to the legacy single-playbook workflow only.

- **Plan**: the host is listed under "⏳ Deferred" with every reason and the ETA; the plan stays clean.
  The signed plan marker records the deferred hosts and the apply limit (the plan's hosts minus them).
- **Apply**: runs exactly that limit, so the deferred hosts are skipped, and says so. An apply where
  every planned host is deferred is refused ("plan again once they're free").
- **Catch-up** (`ferry serve`): ferry remembers the hosts an apply skipped (or that deferred during
  it). Once the change merges, it plans the default branch on just those hosts and applies the ones
  that plan clean and aren't deferred any more. It re-checks a host at its `until`, or every
  `FERRY_CATCHUP_INTERVAL_MINUTES` (15) when there is no ETA. It only does this while the default
  branch has the same content as a commit ferry recently applied cleanly to that inventory (the
  change itself, or a later one). If something else landed in between, nobody planned that against
  these hosts, so ferry records them as **superseded** and leaves them to the next change that plans
  them. Every outcome (caught up, still deferred, superseded, not clean, apply failed, covered by a
  later apply, change closed unmerged) is appended to the skipping apply's audit page, and the
  outcomes that need a person are noted briefly on its change. A host pending longer than
  `FERRY_CATCHUP_OVERDUE_HOURS` (24) counts in `ferry_deferred_hosts_overdue`; alert on it.
- Catch-up takes the inventory lock like any run (a lock held by the merged change itself is
  stale), honours the apply switch, and posts no plan comment: its plan and apply are audit records
  of their own ("catch-up plan", "catch-up apply") linked from the original run.
- Drift does not write to a deferred host. `ferry plan` / `ferry apply` in CI report deferred hosts
  the same way, but only `ferry serve` catches up.

A generic guard play can collect reasons from any number of checks, so ferry and the guard never need
to change when a new reason appears. With Ansible local facts, each role ships an executable
`/etc/ansible/facts.d/defer_<name>.fact` that prints `{"defer": bool, "reason": str, "until"?: str}`,
and one play at the top of the playbook gathers `ansible_local`, collects every `defer_*` that says
`defer: true` (and every check that errored as "check <name> unknown"), sets `ferry_defer` and fails.
Wrap each check in a timeout: Ansible has no per-fact timeout, so a hanging check hangs the guard.
Compute the latest `until` on parsed times, not strings, unless every check emits UTC `Z`.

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
