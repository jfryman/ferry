# Configuration reference

## Allowed extra variables

Values are saved in ferry's state and shown on authenticated job and audit pages.
They are also visible in change comments, so never use secrets.
The unauthenticated `GET /jobs` representation contains only names that
passed the trusted allowlist, never their values. Old rows without this data
retain their existing representation.

Extra variables require **named projects**: put `extra_vars: [app_apply_now]` on
a `playbooks` entry, never at the top level. Missing or empty means none. To
convert `playbook: site.yml` into one named project, replace that line with:

```yaml
playbooks:
  - name: site
    path: site.yml
    extra_vars: [app_apply_now, app_label]
```

Names must be plain identifiers, not `ansible_*`, `ferry_*`, `__*`, Ansible magic
variables, reserved play/task names or template helpers.
The allowlist changes the effective configuration digest; plan again after changing
it. Empty or absent lists preserve existing digests.

With `ferry serve`, both code hosts accept:

```text
/ferry plan homelab -p site -e '{"app_apply_now": false}' --extra-vars app_label=preview
/ferry apply homelab -p site
```

The first value is a boolean; `-e app_apply_now=false` instead supplies the **text**
`"false"`, not a boolean, and can behave differently in Ansible conditions. The
plan lists every value and its type at the top. Use JSON for booleans, numbers,
arrays, objects and null. Repeat `-e`/`--extra-vars` for distinct names. Duplicate
names, `@file`, non-finite numbers, template markers (`{{`, `{%`, `{#`), and
`#jinja2:` headers (any case, anywhere in strings or keys) are refused recursively.
Object keys starting with `__ansible` (any case) are refused at every depth because
Ansible interprets them as JSON type tags. Input and encoded data are limited to
4096 bytes and 20 levels of nesting. Quote the **entire** option value when it
contains spaces: `-e 'app_label=two words'`, **not** `-e app_label='two words'`.
Partial shell quoting is refused with a reply. No shell is involved.

Never put a secret here: everyone who can read the change can read these values.
Apply accepts no extra-variable option; it reuses exactly the signed plan's data,
through a private temporary file rather than command arguments.
A hard kill can leave the temporary file containing the values behind, inside a
private directory with the file mode set to 0600.
A playbook can print the values in results, errors or diffs.
Removing a name
from the default-branch allowlist requires replanning before apply.

An extra-variable apply leaves the project and aggregate apply status incomplete,
even when it changes nothing. Use a plain whole-project plan and apply, or enable
`apply.auto_pass_unchanged` and obtain a plain clean unchanged plan. As with ordinary
completion, a plain plan that matches no hosts clears the obligation even without
auto-pass; for a named project no longer affected after a push, request that plain
project plan explicitly. A partial `--limit`/`--tags` replan cannot clear it.

Automatic plans, drift and catch-ups never inherit these values. These applies do
not schedule deferred-host catch-up, like all named-project applies; plan those
hosts explicitly. Existing legacy catch-up behavior is unchanged. Operator
`ferry run`, standalone `ferry plan` and the legacy CI-trigger listener do not
accept extra variables: only the service loads a trusted default-branch allowlist.

Plain 0.23.0 plan records remain valid and are serialized as before. Variable-bearing
plans use a configuration value 0.23.0's apply gate refuses, rather than silently
dropping their data after downgrade. Remove the new allowlists before running an
older config parser, then make fresh plain plans.

ferry has two kinds of configuration:

- **`ferry.yaml`**, in the config repository. It describes the repository: inventories, scope,
  apply rules. Under `ferry serve` it is read from the default branch.
- **Environment variables**, on the service, the executor or the CI job. They describe the
  deployment: credentials, paths, limits, switches. Nothing in the repository can change them.

Contents:

- [`ferry.yaml`](#ferryyaml)
- [Environment: `ferry serve`](#ferry-serve)
- [Environment: `ferry executor`](#ferry-executor)
- [Environment: CI driver and CLI](#ci-driver-and-cli)
- [Environment: `ferry run`](#ferry-run)
- [CLI](#cli)
- [HTTP endpoints](#http-endpoints)

## `ferry.yaml`

Every key has a default. A repository with no `ferry.yaml`, a `site.yml` and an `inventory`
directory works. Run-only serve explicitly requires default-branch `ferry.yaml`. Unknown keys are an error.

A fuller example:

```yaml
playbooks:
  - {name: site, path: site.yml}
  - {name: users, path: users.yml}
  - {name: database, path: database.yml, inventory: lab}
  - {name: replica, path: replica.yml, autoplan: false}
inventories:
  - name: lab
    path: inventories/lab
  - name: production
    path: inventories/production
    apply:
      allowed_users: [alice, bob]
      min_approvals: 2
      run_allowed: [operators]
apply:
  require_inventory: true
base_branches: [release]
drift:
  report_pre_role: host_guard
policy:
  check_mode_false_allow: ["roles/probe/tasks/*.yml"]
redact:
  env_vars: [MY_SERVICE_TOKEN]
```

### Top level

| Key | Default | Meaning |
|---|---|---|
| `playbook` | `site.yml` | Legacy single-playbook mode, unchanged when `playbooks` is absent. Mutually exclusive with `playbooks`. |
| `playbooks` | absent | Nonempty ordered list of named projects; replaces `playbook`. See [Named projects](#named-projects). |
| `inventories` | one inventory named `default` at `inventory` | See [Inventories](#inventories). At least one is required. |
| `base_branches` | `[]` | Branches, besides the default branch, that changes may target. Changes into any other branch are never planned or applied. |
| `max_comment_chars` | `60000` | Upper bound on the size of a comment ferry posts |
| `apply`, `scope`, `drift`, `guard`, `policy`, `redact`, `ssh`, `report` | | Sections below |

### Named projects

Use `playbooks` **or** the legacy `playbook`, never both. Entries are mappings, not a list of
paths. Include the former default as a named project when migrating; it is not added implicitly.

| Key | Default | Meaning |
|---|---|---|
| `name` | required | Unique command/marker identity, 1–100 characters: starts with a letter, digit or underscore; the rest may also contain dots and hyphens. |
| `path` | required | Repository-relative `.yml` or `.yaml` playbook path; absolute paths and traversal are refused. |
| `inventory` | all inventories | Optional name of one configured inventory. |
| `autoplan` | `true` | Include this project when affected in bare and automatic plans. `false` requires an explicit `-p NAME` plan; it does not remove the project from the inventory apply gate or disable drift. |
| `drift` | `true` | Check this project during drift runs on its bound inventories. `false` excludes it and removes its previous metric series when another enabled project next reports that host. If no project still targets the host, an operator must remove its old file. |
| `scope` | absent (changed-file scope) | Only `all` is accepted: a reaching PR change runs its plays without a host limit. PR plans refuse `--limit`. |

`/ferry plan -p users` and `/ferry apply --playbook users` select the **name**, not the path.
Each project has its own scope and signed plan. Bare apply selects every affected `autoplan: true`
project; a missing or stale plan still causes a precheck refusal. Affected `autoplan: false` projects
are selected only with a trusted current-head plan. Omitted manual projects are listed with explicit
plan commands and keep the aggregate inventory gate closed. All selected apply gates, including
configuration, scope, age and applicability, are prechecked before execution. Projects then run in
YAML order across inventories, visiting each project's inventories in inventory order. Every
affected project must have applied or qualify as nothing to apply for the inventory gate to pass.
See [Named playbook projects](concepts.md#named-playbook-projects) for scope rules and limits.

See [All-host projects](concepts.md#all-host-projects) for matching rules, guard requirements, tags, operator-run limits and upgrade/downgrade behavior.

Drift checks every enabled project in YAML order, independent of `autoplan`. Named projects are not added to deferred-host
catch-up tracking, including the first project. Migrating from `playbook` to `playbooks` changes
the effective configuration digest and requires re-planning open changes. Changing `drift` alone
does not invalidate plans. Omitting `playbooks` retains legacy behavior.

### `report`

How plan and apply results are shown ([the report](concepts.md#the-report)). Presentation only: not
part of the plan digest, so changing it never invalidates a plan.

| Key | Default | Meaning |
|---|---|---|
| `classes` | `[]` | Inventory groups that are machine classes, in priority order. A host belongs to the first one it is in, or to `unclassified`. Empty: each host's smallest group among the planned hosts stands in. |
| `comment_chars` | `10000` | The comment's size target when the full report is published next to it. Without a published report the comment may use `max_comment_chars`. At least 2000. |
| `publish` | `true` | Publish the full report (a GitHub check run, a GitLab upload) and link it from the comment. `false`: everything goes in the comment. |

```yaml
report:
  classes: [compute, storage, daq]
```

### `ssh`

| Key | Default | Meaning |
|---|---|---|
| `known_hosts` | unset | Repository-relative file containing pinned SSH host keys or `@cert-authority` lines. Absolute paths, traversal and symlinks escaping the repository are refused. |

```yaml
ssh:
  known_hosts: ssh/known_hosts
```

Under `ferry serve`, both the path and file come from the **trusted default branch**, never
from a PR head. Every service job (plan/apply/drift, including the executor) gets
`ANSIBLE_HOST_KEY_CHECKING=True` and SSH options `UserKnownHostsFile=<trusted path>`,
`GlobalKnownHostsFile=/dev/null`, `StrictHostKeyChecking=yes` through
`ANSIBLE_SSH_COMMON_ARGS`. No `/etc/ssh` writes are needed. Configured files must be readable,
nonempty UTF-8, at most 256 KiB; validation happens before credential issuance.
The CI driver uses its own checkout, consistent with its existing config trust model.

`ferry run` receives the exact default-branch file contents from the service, uses a temporary
local copy, and never consults the PR/local checkout for these pins. This requires API 5
`run.known_hosts`; upgrade the service before the CLI. `--no-host-key-checking` conflicts with
configured pins and refuses before Ansible; the service may already have issued the short-lived
certificate. With the key unset, existing system/user host-key behavior and the lab flag are
unchanged. Adding this schema section changes the config digest: re-plan existing changes.

### Inventories

Each entry in `inventories`:

| Key | Meaning |
|---|---|
| `name` | The inventory's name, used in commands, locks and statuses |
| `path` | Directory or file relative to the repository root, passed to `ansible-playbook -i` |
| `apply` | Optional overrides for this inventory. Only `allowed_users`, `min_approvals`, `run_allowed` and `auto_pass_unchanged` can be set here. |

### `apply`

| Key | Default | Meaning |
|---|---|---|
| `min_approvals` | `1` | Approvals needed to apply |
| `allow_author_approval` | `false` | If true, the author's own approval counts, and so do approvals from people who pushed to the change. For single-maintainer repositories. |
| `allowed_users` | `[]` | If set, only these users may apply. They still need write access. Empty: anyone with write access. |
| `require_clean_plan` | `true` | Refuse to apply when the plan had failed, unreachable or blocked hosts |
| `max_plan_age_hours` | `24` | A plan older than this must be re-run |
| `require_up_to_date` | `true` | Refuse to apply a change that is behind its base branch |
| `require_inventory` | `false` | With several inventories, refuse a bare apply. Each inventory must be named. Not needed for an inventory whose plan matched no hosts: a bare apply skips it. |
| `run_allowed` | `[]` | Subjects or groups that may use [`ferry run`](run.md#authorization) on an inventory. Empty refuses all. |
| `auto_pass_unchanged` | `false` | A qualifying clean unchanged plan counts its project as nothing to apply ("no changes, nothing to apply (auto)"), and bare apply skips it. The inventory status succeeds only when every affected project is complete. Only a whole-project plan (no `--limit`, `--tags` or `--skip-tags`) that reached at least one host, with 0 changed and 0 failed tasks and no deferred hosts, of a head that is still the head and not behind its base. See [Fewer round trips](concepts.md#fewer-round-trips). |
| `auto_rebase` | `false` | GitLab: a change behind its base is rebased with GitLab's rebase API instead of being refused or planned stale. This rewrites the branch's commits; ferry does not run a local force-push. The new head is planned again by its push event. A conflicting rebase falls back to the usual refusal. Top level only. |
| `keep_approval_on_same_diff` | `false` | GitLab: an approval of an earlier head still counts when the change's diff is unchanged since (a pure rebase): GitLab's patch-id and ferry's verbatim diff fingerprint must both match. Any change to the diff needs a fresh approval. Top level only. |

### `scope`

| Key | Default | Meaning |
|---|---|---|
| `ignore` | `*.md`, `docs/**`, `lode/**`, `tests/**`, `.gitlab-ci.yml`, `.gitignore`, `.yamllint*`, `.ansible-lint*`, `ci/**` | Changed files matching these globs never affect hosts |
| `roles_dir` | `roles` | Where roles live |

### `drift`

| Key | Default | Meaning |
|---|---|---|
| `textfile_dir` | `/var/lib/prometheus/node-exporter` | The node_exporter textfile directory on the hosts |
| `textfile_name` | `ansible_drift.prom` | The file ferry writes there. Ansible fills in templates: use `"ansible_drift_{{ inventory_hostname }}.prom"` when one machine has two names in the inventory |
| `report_pre_role` | empty | A role run on each host before ferry writes the file, for example a busy-host guard. Empty disables it. |
| `become` | `true` | Whether the report play uses `become` |

Named-project drift adds a `playbook` label to every host and combined-artifact series. Keep that
label in staleness alerts; see [drift](concepts.md#drift) for timestamp preservation, timestamp 0 for
never-checked known targets, and unknown-coverage failures. `FERRY_JOB_TIMEOUT_MINUTES` is per Ansible
invocation, so the full inventory job and its one credential bundle must accommodate all projects.

### `guard`

| Key | Default | Meaning |
|---|---|---|
| `busy_marker` | `FERRY_HOST_BUSY` | A failed task whose message starts with this means the host refused to be touched. See [Busy hosts](concepts.md#busy-hosts). |
| `defer_fact` | `ferry_defer` | The host fact a guard sets before failing to defer a host: `{"reasons": [...], "until": "<UTC>"}`. See [Deferred hosts](concepts.md#deferred-hosts). |

### `policy`

| Key | Default | Meaning |
|---|---|---|
| `check_mode_false_allow` | `[]` | Globs of files where `check_mode: false` is allowed |
| `deny_patterns` | `pipe` lookups and queries, and the `reboot` module | Regexes never allowed on any scanned line |
| `scan_globs` | `*.yml`, `*.yaml`, `playbooks/**/*.yml`, `roles/**/*.yml`, `roles/**/*.yaml` | The files the policy scans |

### `redact`

| Key | Default | Meaning |
|---|---|---|
| `patterns` | `[]` | Extra regexes whose matches are masked in anything ferry posts |
| `env_vars` | `[]` | Environment variables whose exact values are masked |
| `sensitive_paths` | `/etc/shadow*`, `/etc/gshadow*`, `*.key`, `*.pem`, `*/.vault-token`, `*/id_rsa*`, `*/id_ecdsa*`, `*/id_ed25519*`, `*/ssh_host_*_key` | Diffs of files matching these globs are never shown |

## `ferry serve`

`ferry serve --help` prints most of this list.

### Core

| Variable | Default | Meaning |
|---|---|---|
| `FERRY_MODE` | `webhook` | Explicit `run-only` disables webhook intake, workers and drift; see [run-only service](serve.md#run-only-service). Missing App variables never change the mode. |
| `FERRY_RUN_REPO_URL` | required in run-only | HTTPS config repository URL without embedded credentials, query or fragment |
| `FERRY_RUN_REPO_TOKEN_FILE` | required in run-only | Read-only Contents token file, re-read on each trusted-branch fetch |
| `FERRY_VCS` | `gitlab` if `FERRY_GITLAB_URL` is set, else `github` | `github` or `gitlab`. The global `--vcs` flag overrides it. |
| `FERRY_LOCK_DB` | required (the image sets `/var/lib/ferry/state/locks.db`) | The state file. Keep it on persistent storage. |
| `FERRY_WEBHOOK_SECRET_FILE`, `FERRY_WEBHOOK_SECRET`, `FERRY_WEBHOOK_SECRET_OPENBAO` | one required in webhook mode | The webhook secret: file, inline or KV v2 startup source. Sources are exclusive. |
| `FERRY_WORKDIR` | `/var/lib/ferry/work` | Checkouts and caches |
| `FERRY_LISTEN` | `0.0.0.0:8080` | `host:port` to listen on |
| `FERRY_DEFAULT_BRANCH` | GitHub: `main`. GitLab: the project's default branch. | The branch `ferry.yaml` is read from; explicitly required in run-only mode (set the actual default branch) |
| `FERRY_SSH_USER` | unset | The remote user for Ansible, for example `root` |
| `FERRY_STARTUP_ATTEMPTS` | `8` | Attempts to reach the code host at start, with backoff |
| `FERRY_JOB_HISTORY` | `200` | Finished jobs kept for `GET /jobs`. Jobs that wait or run are always kept |
| `FERRY_JOB_TIMEOUT_MINUTES` | `0` (no limit) | Kill a plan, apply or drift run after this long |
| `FERRY_DRIFT_INTERVAL_HOURS` | `0` (disabled) | Run drift this often |
| `FERRY_CATCHUP_INTERVAL_MINUTES` | `15` | Re-check [deferred hosts](concepts.md#deferred-hosts) waiting for catch-up this often when they gave no ETA; `0` stops re-checks (they stay pending and become overdue) |
| `FERRY_CATCHUP_OVERDUE_HOURS` | `24` | A deferred host pending catch-up longer than this counts in `ferry_deferred_hosts_overdue` |
| `FERRY_COMMIT_STATUS` | off | `1` posts [commit statuses](serve.md#commit-statuses) |

### GitHub

| Variable | Default | Meaning |
|---|---|---|
| `FERRY_GITHUB_REPO` | required | `OWNER/NAME` of the config repository |
| `FERRY_GITHUB_APP_ID` | required | The App's id |
| `FERRY_GITHUB_APP_KEY_FILE`, `FERRY_GITHUB_APP_KEY`, `FERRY_GITHUB_APP_KEY_OPENBAO` | one required | App PEM: file, inline or KV v2 startup source. Sources are exclusive. |
| `FERRY_GITHUB_INSTALLATION_ID` | looked up | The installation id |
| `FERRY_GITHUB_OWN_CHECKS` | empty | Comma-separated required check names that ferry's merge-rule gate ignores |
| `GITHUB_API_URL` | `https://api.github.com` | For GitHub Enterprise Server |
| `FERRY_GITHUB_GIT_URL` | `https://github.com` | For GitHub Enterprise Server |

### GitLab

| Variable | Default | Meaning |
|---|---|---|
| `FERRY_GITLAB_URL` | required | The GitLab base URL |
| `FERRY_GITLAB_PROJECT` | required | `GROUP/NAME` or the numeric id |
| `FERRY_GITLAB_TOKEN_FILE`, `FERRY_GITLAB_TOKEN`, `FERRY_GITLAB_TOKEN_OPENBAO` | one required | Project access token: file, inline or KV v2 startup source. File is re-read on use; KV rotation requires restart. Sources are exclusive. |
| `FERRY_GITLAB_GIT_URL` | the project's `http_url_to_repo` | The git remote |

### Webhook intake

| Variable | Default | Meaning |
|---|---|---|
| `FERRY_WEBHOOK_MAX_AGE_MINUTES` | `10` | Refuse events whose own timestamps are older |
| `FERRY_MAX_BODY_BYTES` | `1048576` | Larger request bodies get 413 |

### Switches

| Variable | Default | Meaning |
|---|---|---|
| `FERRY_ALLOW_COMMANDS` | `plan,apply` | The comment commands this ferry takes. `plan` alone makes it plan-only. |
| `FERRY_DISABLE_AUTOPLAN` | off | `1` plans only on `/ferry plan`, never on push |
| `FERRY_SWITCH_DIR` | the directory of `FERRY_LOCK_DB` | Where the `disable-apply` and `disable-autoplan` switch files live |

### Audit pages

Every plan and apply recorded as a permanent page, and followed live from its first comment on; linked from
the comments and commit statuses. See [audit pages](audit.md).

| Variable | Default | Meaning |
|---|---|---|
| `FERRY_AUDIT_DB` | unset (off) | Append-only SQLite file for audit records, on local persistent storage; DELETE rollback journal; one audit file per state file |
| `FERRY_AUDIT_URL` | required with `FERRY_AUDIT_DB` | Base URL comments link to: `<url>/runs/<id>` |
| `FERRY_AUDIT_PORT` | `0` | Serve `/runs` only on this port; `0`: on the main port |
| `FERRY_AUDIT_AUTH` | `header` | `header`: require the login proxy's user header; `off`: no check (local use only) |
| `FERRY_AUDIT_USER_HEADER` | `x-authentik-username` | The proxy's user header (oauth2-proxy: `x-forwarded-user`) |
| `FERRY_AUDIT_GROUPS_HEADER` | `x-authentik-groups` | The proxy's groups header (oauth2-proxy: `x-forwarded-groups`) |
| `FERRY_AUDIT_GROUPS` | none | Comma-separated; the groups header must name one |
| `FERRY_LIVE_MAX_PER_RUN` | `100` | Live run view (#156): most viewers streaming one run or one job's page; past it, 503 |
| `FERRY_LIVE_MAX_VIEWERS` | `400` | Most live streams in all; streams don't count against `FERRY_MAX_CONNECTIONS` |

### OpenBao

Per-job credentials are enabled by setting `FERRY_OPENBAO_ADDR`.

| Variable | Default | Meaning |
|---|---|---|
| `FERRY_OPENBAO_ADDR` | unset | The OpenBao address; required in run-only |
| `FERRY_OPENBAO_JWT_FILE` | required with the address | The workload identity token file; required in run-only |
| `FERRY_OPENBAO_CA_CERT` | system trust | CA bundle for OpenBao's TLS certificate |
| `FERRY_OPENBAO_AUTH_MOUNT` | `jwt-nomad` | The auth mount to log in at |
| `FERRY_OPENBAO_AUTH_ROLE` | `ferry` | The auth role |
| `FERRY_OPENBAO_SSH_MOUNT` | `ssh-client-signer` | The SSH secrets engine mount |
| `FERRY_OPENBAO_SSH_ROLE` | `ferry` | The SSH signing role |
| `FERRY_OPENBAO_SSH_TTL` | the role's `ttl` | Certificate TTL to request, for example `20m` |
| `FERRY_OPENBAO_SSH_PRINCIPAL` | the role's `default_user` | `valid_principals` to request |
| `FERRY_OPENBAO_SSH_KEY_TYPES` | `ed25519` | SSH key types the CA's roles sign, comma-separated, preferred first: `ed25519`, `ecdsa-p256`, `ecdsa-p384`, `ecdsa-p521`. Jobs generate the first; `ferry run` is told the list and any listed type is accepted from it. See [SSH key types](serve.md#ssh-key-types) |
| `FERRY_OPENBAO_VAULT_PASSWORD_PATH` | unset | kv-v2 data path of the ansible-vault password |
| `FERRY_OPENBAO_VAULT_PASSWORD_FIELD` | `password` | The field at that path |
| `FERRY_OPENBAO_PLAYBOOK_TOKEN` | off | `1` gives playbooks the job's token as `VAULT_TOKEN` |

### Executor and collections

| Variable | Default | Meaning |
|---|---|---|
| `FERRY_EXECUTOR_SOCKET` | unset | Run playbooks in `ferry executor` over this Unix socket |
| `FERRY_GALAXY` | `install` | `install` or `skip` for the change's `requirements.yml` |
| `FERRY_GALAXY_SERVER` | unset | Pin the Galaxy server. Requirements naming another source fail. |
| `FERRY_GALAXY_TIMEOUT_SECONDS` | `300` | Kill `ansible-galaxy` after this long |
| `FERRY_COLLECTIONS_MAX_AGE_DAYS` | `14` | Prune collection caches unused this long. `0`: never. |
| `FERRY_GIT_TIMEOUT_SECONDS` | `300` | Timeout for any one git fetch or checkout |

### Operator runs

| Variable | Default | Meaning |
|---|---|---|
| `FERRY_RUN_OIDC_ISSUER` | unset | The identity issuer; required in run-only. The run API is off unless this and the audience are set. |
| `FERRY_RUN_OIDC_AUDIENCE` | unset | The expected audience; required in run-only |
| `FERRY_RUN_ALLOWED_SUBJECTS` | empty | Comma-separated subjects allowed to use the API; this or the groups allowlist is required in run-only |
| `FERRY_RUN_ALLOWED_GROUPS` | empty | Comma-separated groups allowed to use the API; this or the subjects allowlist is required in run-only |
| `FERRY_RUN_LEASE_SECONDS` | `300` | Lease length |
| `FERRY_RUN_CERT_TTL` | `15m` | Certificate TTL for CLI runs. Accepts `900`, `900s`, `15m`, `1h`. |
| `FERRY_RUN_NAME_CLAIM` | `name` | The signed claim used as a display name |
| `FERRY_RUN_SSH_ROLE` | the service's role | SSH signing role for CLI certificates ([run.md](run.md)) |
| `FERRY_RUN_SSH_PRINCIPAL` | the service's principal | Principal requested for CLI certificates |

## `ferry executor`

| Variable | Default | Meaning |
|---|---|---|
| `FERRY_EXECUTOR_SOCKET` | required | The Unix socket to listen on, for example `/run/ferry/executor.sock` |
| `FERRY_WORKDIR` | `/var/lib/ferry/work` | The service's work directory. Jobs may only run in checkouts under it. |
| `FERRY_EXECUTOR_MUST_NOT_READ` | empty | Colon-separated paths of service secrets. The executor refuses to start if it can read any. |
| `FERRY_EXECUTOR_COLLECTIONS` | `$TMPDIR/ferry-collections` | A writable cache for collections. Put it on [storage that outlives a restart](serve.md#keep-the-cache-across-restarts). |
| `FERRY_EXECUTOR_ANSIBLE_PLAYBOOK` | `ansible-playbook` | The `ansible-playbook` binary to run |
| `FERRY_EXECUTOR_ANSIBLE_GALAXY` | `ansible-galaxy` | The `ansible-galaxy` binary to run |

## CI driver and CLI

Used by `ferry plan`, `apply`, `unlock`, `drift`, `scope` and `policy`.

| Variable | Meaning |
|---|---|
| `FERRY_VCS` | `gitlab` (the default for these commands) or `github` |
| `FERRY_GITLAB_TOKEN` | GitLab API token (required for GitLab) |
| `CI_API_V4_URL`, `CI_PROJECT_ID`, `CI_MERGE_REQUEST_IID`, `CI_COMMIT_SHA`, `GITLAB_USER_LOGIN` | GitLab CI's own variables: API URL, project, merge request, commit, user |
| `CI_JOB_URL` | Linked from comments |
| `CI_DEFAULT_BRANCH`, `FERRY_DEFAULT_BRANCH` | The default branch. `FERRY_DEFAULT_BRANCH` wins. |
| `FERRY_MR_IID` | The merge request, when `CI_MERGE_REQUEST_IID` is not set |
| `FERRY_USER` | The commenting user. Trusted only when `CI_PIPELINE_SOURCE` is `trigger`. |
| `FERRY_TAGS` | `ferry plan` only: default for `--tags`, a validated comma-separated Ansible task selection. Apply uses the plan's; automatic push/MR pipelines ignore it, and drift does not inherit it. |
| `FERRY_SKIP_TAGS` | `ferry plan` only: default for `--skip-tags`, the same tag-list validation. Apply uses the plan's; automatic push/MR pipelines ignore it, and drift does not inherit it. |
| `FERRY_PLAYBOOK` | Default project name for `-p`/`--playbook` on `ferry plan` and `ferry apply`. Automatic push/MR plans ignore it; drift does not inherit it. |
| `FERRY_LIMIT` | `ferry plan` only: the default for `--limit`, an Ansible host pattern that [narrows the plan](concepts.md#limiting-a-plan). `ferry apply` uses the plan's. |
| `FERRY_GITHUB_TOKEN` | GitHub token (required for GitHub) |
| `FERRY_GITHUB_REPO`, `GITHUB_REPOSITORY` | The repository as `OWNER/NAME` |
| `FERRY_GITHUB_BOT` | ferry's own login on GitHub |
| `FERRY_GITHUB_OWN_CHECKS` | As for the service |
| `GITHUB_API_URL` | For GitHub Enterprise Server |
| `FERRY_LOCK_DB` | The lock file (GitHub), and the default location of `ferry switch` files |

## `ferry run`

On the operator's workstation:

| Variable | Meaning |
|---|---|
| `FERRY_SERVICE_URL` | Default for `--service`. Set this or pass the flag. |
| `FERRY_RUN_TOKEN_COMMAND` | Default for `--token-command` |

## CLI

Global flags, placed before the command:

| Flag | Meaning |
|---|---|
| `--repo DIR` | The config repository checkout. Default: the current directory. |
| `--config FILE` | Default: `ferry.yaml` |
| `--vcs gitlab\|github` | The code host. Default: `FERRY_VCS`, else `gitlab`. |
| `--api-url URL` | The code host API URL |
| `--project ID` | GitLab project id or path, or GitHub `OWNER/NAME` |
| `--lock-db FILE` | GitHub: the lock file |

Commands:

| Command | Flags |
|---|---|
| `ferry plan` | `--inventory NAME`, `--mr N`, `--sha SHA`, `--user NAME`, `-p`/`--playbook NAME`, `--limit PATTERN`, `--tags LIST`, `--skip-tags LIST`, `--summary FILE` (write a JSON summary) |
| `ferry apply` | `--inventory NAME`, `--mr N`, `--sha SHA`, `--user NAME`, `-p`/`--playbook NAME`, `--summary FILE`. Host/task selections come from each project's plan. |
| `ferry drift` | `--inventory NAME`, `--sha SHA`, `--no-report` (do not write textfiles on hosts), `--out DIR` (default `ferry-drift`). Drift remains credential-free and takes no code-host lock in this CLI driver. |
| `ferry unlock` | `--inventory NAME`, `--commit SHA` (default `CI_COMMIT_SHA`) |
| `ferry scope FILE...` | `--inventory NAME` |
| `ferry policy` | none |
| `ferry serve` | none. Settings come from the environment. |
| `ferry executor` | none. Settings come from the environment. |
| `ferry switch [apply\|autoplan] [on\|off]` | `--reason TEXT`. With no arguments, shows the switches. |
| `ferry run PLAYBOOK` | `-i`/`--inventory NAME`, `--limit PATTERN` (validated and resolved before credentials; requires `run.limit_checked`), `--skip-tags LIST` (requires `run.skip_tags`; same validation as tags), `--tags LIST` (validated comma-separated tag names; see run.md), `--apply`, `--reason TEXT`, `--service URL`, `--token-command CMD`, `--insecure-http`, `--no-host-key-checking`. See [`ferry run`](run.md#usage). |

Exit codes: `plan`, `apply`, `drift` and `policy` exit 1 when the result is not ok. `ferry run`
returns Ansible's exit code, 1 for a refusal, and 130 when interrupted.

## HTTP endpoints

See [`ferry serve`](serve.md#http-endpoints-and-edge-routing) for the table and the routing rules,
and [`ferry run`](run.md#the-run-api) for the run API.

## API compatibility and version discovery

`ferry version [--service URL]` reports CLI and service versions, API and capabilities.
The URL defaults to `FERRY_SERVICE_URL`. `GET /api/version` and the `Ferry-API` response
header describe compatibility; unknown API request fields are refused. See [API](api.md).

### Startup secrets from OpenBao

| Variable | Meaning |
|---|---|
| `FERRY_GITHUB_APP_KEY_OPENBAO` | GitHub App PEM, `<kv-v2 data path>#<field>` |
| `FERRY_WEBHOOK_SECRET_OPENBAO` | Webhook secret, same syntax |
| `FERRY_GITLAB_TOKEN_OPENBAO` | GitLab token, same syntax |
| `FERRY_GITHUB_APP_KEY` | Inline alternative to `FERRY_GITHUB_APP_KEY_FILE` |

Exactly one of the inline, `_FILE`, or `_OPENBAO` sources may be set per secret.
OpenBao sources require `FERRY_OPENBAO_ADDR` and `FERRY_OPENBAO_JWT_FILE` and use the existing
CA/auth mount/auth role settings. Values are read at startup into memory only, with a workload
login whose token is revoked after the read. **Restart ferry to rotate the startup secrets listed here**;
GitLab token files retain their existing per-request reread behavior. Transport/5xx failures
use `FERRY_STARTUP_ATTEMPTS`; auth/permission and configuration failures are fatal.
Memory-only values are included in service output/error redaction; upstream startup error bodies
are withheld. Grant the workload role read access only to the required KV v2 data paths.

### Cut-off inventory blocks

The service records each apply's `FERRY_JOB_TIMEOUT_MINUTES` deadline before dispatch. A cut-off
apply creates a durable block independent of `FERRY_JOB_HISTORY` and inventory locks. No new
setting disables this gate. Without a recorded positive limit, release requires an executor idle
confirmation or explicit `--unverified` acknowledgement; changing the setting later does not bound
the earlier run. Operator applies use the recorded job limit, not certificate expiry, as the
release deadline after a missing finish report.

`GET /jobs` adds `inventory_blocks` (inventory, code, run id, job, time). `GET /metrics` adds the
unlabelled `ferry_inventory_blocks` gauge. `/ferry release INVENTORY CODE REASON` requires an open
change, a non-bot account with live apply access, and the trusted inventory's
`apply.allowed_users`, when set. See [recovery](operations.md#inventory-blocked-after-a-cut-off-apply).


### S3 deployment settings

See [S3 service mode](s3.md#settings) for the complete S3 settings table,
`ferry s3-init`, bucket permissions, local-path startup checks and shared switches.
The [credential rotation rules](s3.md#rotate-s3-credentials) apply only to the two
S3 key sources; the startup secrets listed above are unchanged.

### Releasing a block in run-only mode

See [run-only block recovery](operations.md#releasing-a-block-in-run-only-mode)
for `ferry run --release`, the exact block code and the shared release gates.
