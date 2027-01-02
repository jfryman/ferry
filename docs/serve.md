# `ferry serve`

`ferry serve` is the Atlantis-style deployment: one long-running service that receives webhooks,
holds the credentials, and runs plans and applies one job at a time. Nothing in a change can alter
how the service treats it.

- [Request flow](#request-flow)
- [What you deploy](#what-you-deploy)
- [Container image](#container-image)
- [Minimal configuration](#minimal-configuration)
- [The plan rule](#the-plan-rule)
- [Comment commands](#comment-commands)
- [Credentials from OpenBao](#credentials-from-openbao)
- [The executor](#the-executor)
- [Collections](#collections)
- [Webhook intake](#webhook-intake)
- [Commit statuses](#commit-statuses)
- [HTTP endpoints and edge routing](#http-endpoints-and-edge-routing)
- [Deployment examples](#deployment-examples)
- [S3 service mode](s3.md)

For the code host side (GitHub App, GitLab token and webhook) see [Backends](backends.md). For
every setting see the [configuration reference](configuration.md#ferry-serve).
For S3-backed active/standby copies, start with [S3 service mode](s3.md).

## Request flow

The diagram shows GitHub. On GitLab, the response is **202 received**, not confirmation
that a job was queued. See [Webhook intake](#webhook-intake).

```mermaid
sequenceDiagram
    participant V as Code host
    participant S as ferry serve
    participant B as OpenBao
    participant X as ferry executor
    participant H as Hosts
    V->>S: POST /webhook
    S->>S: verify, dedupe, check age and access
    S-->>V: 202 queued
    Note over S: one worker, one job at a time
    S->>V: fetch default branch and change head
    S->>S: read ferry.yaml from the default branch
    S->>S: apply gates and lock, before credentials
    S->>B: log in with workload identity
    B-->>S: SSH certificate and vault password
    S->>X: playbook arguments and job credentials
    X->>H: ansible-playbook over SSH
    X-->>S: output and events
    S->>V: plan or apply comment
```

The webhook handler only decides and enqueues, so it answers within the code host's timeout. One
worker thread runs the jobs in order.

## What you deploy

- **One instance** per config repository. Locks live in one SQLite file, as in Atlantis.
- **Persistent storage** for the state file (`FERRY_LOCK_DB`). It holds locks, seen deliveries,
  head arrival times, the job history and operator run leases. Losing it frees every lock.
- **A work directory** (`FERRY_WORKDIR`) for checkouts and caches. It can be ephemeral.
- **The executor** as a second container that shares the work directory and a socket directory with
  the service. Optional, and recommended.
- **OpenBao** for per-job credentials. Optional. Without it, Ansible uses whatever SSH setup the
  container has.
- **A reverse proxy** in front. Only some paths may be public. See
  [edge routing](#http-endpoints-and-edge-routing).
- **Host keys**: commit a file and set `ssh.known_hosts` in default-branch `ferry.yaml`, or retain
  the existing `/etc/ssh/ssh_known_hosts` mount when the key is unset.

## Container image

`ghcr.io/jfryman/ferry` is built for linux/amd64 and linux/arm64, with SBOM and provenance
attestations. It contains ferry, ansible-core, git and ssh, and the OpenTelemetry exporter (off until
`OTEL_EXPORTER_OTLP_ENDPOINT` is set: [traces](operations.md#traces)). Collections are installed at
run time.

| Tag | Built from |
|---|---|
| `vX.Y.Z`, `X.Y`, `latest` | Release tags |
| `edge`, `sha-<short>` | Every push to `main` |

Images from releases after 0.23.0 are signed: GitHub attests which workflow and commit built that digest. The SBOM and
the provenance of each platform hang on the same digest, so a changed SBOM no longer fits. Check it before you rely on
either:

```sh
gh attestation verify oci://ghcr.io/jfryman/ferry:vX.Y.Z --repo jfryman/ferry \
  --signer-workflow jfryman/ferry/.github/workflows/image.yml --source-ref refs/tags/vX.Y.Z
```

This proves where the image comes from, not that the SBOM is complete or the code is good. Then read the SBOM of the
digest you checked:

```sh
docker buildx imagetools inspect ghcr.io/jfryman/ferry@sha256:... --format '{{ json .SBOM }}'
```

Pin a digest in production: `ghcr.io/jfryman/ferry:vX.Y.Z@sha256:...`.

The image is non-root. It has two users: `ferry` (uid 10001) for the service and `ferry-run`
(uid 10002) for the executor. One image runs both commands:

```bash
docker run --stop-timeout 1800 ... ghcr.io/jfryman/ferry:vX.Y.Z                    # ferry serve (the default command)
docker run --stop-timeout 1800 -u 10002 ... ghcr.io/jfryman/ferry:vX.Y.Z executor  # ferry executor
```

The example allows 30 minutes for shutdown. Allow your longest job plus a minute and stop
the executor last (see [Stopping the service](#stopping-the-service)).

Image defaults:

| Variable | Default in the image |
|---|---|
| `FERRY_WORKDIR` | `/var/lib/ferry/work` |
| `FERRY_LOCK_DB` | `/var/lib/ferry/state/locks.db` |
| `ANSIBLE_HOST_KEY_CHECKING` | `True` |

The service listens on port 8080 (`FERRY_LISTEN`, default `0.0.0.0:8080`). The image's health check
calls `/healthz`.

**Host keys are checked.** Without that, anything answering on a host's address would receive an
apply's payload, including values decrypted with the vault password. Set `ssh.known_hosts`
in default-branch `ferry.yaml` to avoid scheduler-injected files, or mount a `known_hosts` file
with pinned keys, or with `@cert-authority` lines if your hosts have signed host certificates.

## Minimal configuration

GitHub:

```bash
FERRY_GITHUB_REPO=example-org/ansible
FERRY_GITHUB_APP_ID=123456
FERRY_GITHUB_APP_KEY_FILE=/run/secrets/app.pem
FERRY_WEBHOOK_SECRET_FILE=/run/secrets/webhook-secret
FERRY_LOCK_DB=/var/lib/ferry/state/locks.db
FERRY_SSH_USER=root
```

GitLab:

```bash
FERRY_GITLAB_URL=https://gitlab.example.com
FERRY_GITLAB_PROJECT=example-group/ansible
FERRY_GITLAB_TOKEN_FILE=/run/secrets/gitlab-token
FERRY_WEBHOOK_SECRET_FILE=/run/secrets/webhook-secret
FERRY_LOCK_DB=/var/lib/ferry/state/locks.db
FERRY_SSH_USER=root
```

At startup the service reads its identity from the code host, so a wrong credential fails fast. If
the code host is unreachable or answers 5xx, it retries with backoff (`FERRY_STARTUP_ATTEMPTS`,
default 8). A 4xx exits at once.

## The plan rule

A plan runs the change's playbooks with real SSH access. Check mode limits what tasks do, but
`check_mode: false` tasks, lookups and plugins run for real. So ferry plans automatically only when
it trusts whoever wrote the code:

- The author has write access (Developer or higher on GitLab).
- For a push into an existing change, the pusher has write access too.

Anyone else's change, or push, gets one note and waits for `/ferry plan` from someone with write
access. That comment vouches for the code the commenter read.

Draft changes and changes from forks are not planned automatically.

## Comment commands

A comment whose first line starts with `/ferry` is a command. All other comments are ignored and
never answered.

| Command | Does | Needs |
|---|---|---|
| `/ferry plan [inventory] [--sha COMMIT] [--limit PATTERN] [--tags LIST] [--skip-tags LIST] [-p NAME]` | Plan affected automatic projects, or select one by `-p`/`--playbook NAME`, optionally [limited](concepts.md#limiting-a-plan) to hosts and [selected tasks](concepts.md#selecting-tasks-in-a-plan) | Write access |
| `/ferry apply [inventory] [--sha COMMIT] [-p NAME]` | Apply the selected named project; without `-p`, select all affected automatic projects and affected manual projects with trusted current-head plans. Every selected [apply gate](concepts.md#apply-gates) must pass; retain each plan's host/task selections | Write access |
| `/ferry unlock [inventory]` | Release this change's lock (all of its locks without an inventory) | Write access |
| `/ferry help` | List the commands | Nothing |

The inventory can also be written `-i NAME` or `--inventory NAME`. `--limit` may be quoted
(`--limit 'all:!printer-2'`) or written `--limit=PATTERN`; `/ferry apply --limit` is refused with a
note, and so is a pattern that fails the character check. `--tags LIST` / `--tags=LIST` and
`--skip-tags LIST` / `--skip-tags=LIST` accept bounded comma-separated tag names, with the same
validation as `ferry run`. Options may appear in any order after the inventory. Apply refuses
`--tags` and `--skip-tags`: change task selection by planning again. Plan and apply comments
show both selections; `/jobs` records them, without adding metric labels. Plans and applies run only
on open changes; `/ferry unlock` also works on a closed or merged one.

**A command runs the commit it was written about.** `/ferry plan` and `/ferry apply` are pinned to
the head as of the comment's creation time. ferry knows when each head arrived from the signed
webhook events it received. It refuses, with a note:

- a head that arrived after the comment,
- a head ferry never saw arrive (a change older than the service).

`--sha <commit>` names the commit outright (7 to 40 hex characters, matched as a prefix of the
head). If the head moves while the job is queued, the job does not run and says so.

**Mistyped commands.** A comment that starts with `/ferry` but does not parse (`/ferry aply`) gets
the help text with what ferry did not understand. Help replies are limited to one per change per
10 minutes.

**Access is checked before a job exists.** A command from someone without write access is refused
in the webhook handler. It costs no job credential.

## Progress on the change

As soon as ferry queues a plan, an apply or a `/ferry unlock`, it posts one comment on the change
(the ack), and edits that same comment as the job goes:

1. `⏳ ferry plan: homelab @ abc12345 queued (job 42)`, within a second or two of the webhook.
   The job number is its id in `GET /jobs` once it finishes.
2. `⚙️ ... running (job 42)`, when the worker starts it.
3. The full result: the plan or apply comment, or the refusal (not approved, locked, the head
   moved). The hidden plan record is on its last line, as in a new comment, so the apply gates
   read it the same way.

With [audit pages](audit.md#from-the-first-comment-on-the-jobs-page) on, 1 and 2 link one page to follow the job
on, the same for the whole job. The result links the record.

The comment that asked for the job also gets an 👀 reaction (GitHub) or award emoji (GitLab). With
[commit statuses](#commit-statuses) on, `ferry/plan: <inventory>` and `ferry/apply: <inventory>`
say `queued` and then `running` at the same moments.

A job writes a new comment instead when:

- the ack can't be edited (deleted, or the code host refuses the edit), or couldn't be posted;
- it has more to say than one comment: the second inventory of a plan, an apply that stops before
  the next inventory;
- a job queued before it already wrote a new comment. The newest plan or `/ferry unlock` comment
  must be the one that ran last, so a result never lands above a newer one. The ack then says
  where the result is.

An automatic plan of a change into a branch ferry doesn't handle gets no ack, as it gets no
comment. An automatic plan that ends up not running (the change moved on, or automatic plans were
switched off while it waited) edits its ack to say so.

**Restarts.** The queue is in memory. When the service starts, it reads the comments of each change whose
job the last run didn't finish, and says what it knows:

| On the change | What ferry does |
|---|---|
| The job's last result, signed by this ferry for this job, commit and inventory | Leaves the comment alone, sets the commit statuses as after a normal end, and records the job with that result. |
| Results for some of the job's inventories | Leaves them alone, names them, and says that the job may have stopped part-way at the others. Records `error`. |
| Another comment in the ack's place, such as a refusal | Leaves it alone and says in a new comment that the job wasn't closed. Records `error`. |
| Only the ack of a running job | Edits it: the job "may have stopped part-way". Records `error`. |
| Only the ack of a queued job | Edits it: nothing ran. Records `error`. |
| The comments can't be read, or can't be written | Leaves the job open, logs it, and tries again every minute between jobs. |

An inventory that had a job of its own since keeps the commit status of that job, also while the job
waits or runs, and isn't called "not run" any more.

ferry saves that a job runs before it starts it. If the state file can't be written (a full disk, for
example), a plan or apply doesn't start, gets no credentials, and says so on the change. Comment again
once the file can be written.

After an `error`, run the command again. The hosts an apply skipped as deferred, and the commit it
applied, are saved before its result is posted. If that fails, the result says "Not saved" and names the
hosts, the commit status is a failure, the job ends as `error`, and an apply of several inventories stops
there. Comment `/ferry apply` again before the merge, once the file can be written: that saves them. The ack's comment id is stored with the job in the
state file; `/jobs` never shows it.

The unlock after a close or merge is the exception: nobody comments on a closed change again, so ferry
saves it and runs it after the restart, before other jobs. It first reads the change. A change that was
reopened in the meantime keeps its locks. So does one that can't be read, until it can: ferry asks again
every minute. Locks that another change holds by then are never touched.

Neither this unlock nor `/ferry unlock` frees a lock while a plan or apply from before the restart may still be
going on the hosts: it is the lock that keeps an operator's run away from them. Three other ways don't wait for
that yet: another change's plan that takes over the lock of a closed one, catch-up that does the same, and the
new plan of a reopened change that reaches no host. With an executor (`FERRY_EXECUTOR_SOCKET`) ferry waits
until the executor is idle, also for a change that is closed after the restart, and refuses `/ferry unlock`
until then. Without one it can't tell. The lock then stays, and the service log names the change and the
inventory: see [Release a stuck lock](operations.md#release-a-stuck-lock).

## Credentials from OpenBao

Set `FERRY_OPENBAO_ADDR` and `FERRY_OPENBAO_JWT_FILE` to give each job its own credentials:

1. The service logs in to OpenBao with its workload identity token (a JWT from Nomad, Kubernetes or
   another issuer).
2. It generates a throwaway SSH key of the configured type and has OpenBao's SSH CA sign it.
3. It reads the ansible-vault password, if `FERRY_OPENBAO_VAULT_PASSWORD_PATH` is set.
4. It revokes its OpenBao token. This happens before any playbook runs.
5. When the job ends, the credential directory is removed.

Each job also gets its own SSH ControlPath, so no job reuses another job's connection.

Things to set deliberately:

- `FERRY_OPENBAO_SSH_TTL`: the certificate lifetime. A certificate outlives its job, because
  revoking the token does not revoke the certificate. Keep it short.
- `FERRY_OPENBAO_SSH_PRINCIPAL`: the principal to request. Keep it narrow.
- `FERRY_OPENBAO_SSH_KEY_TYPES`: the SSH key types your CA signs (below).
- `FERRY_JOB_TIMEOUT_MINUTES`: kills a run after this long. Keep it below the certificate TTL, or
  a long apply fails on new connections halfway.
- `FERRY_OPENBAO_PLAYBOOK_TOKEN=1`: keeps the token alive and passes it to playbooks as
  `VAULT_TOKEN`, for `community.hashi_vault` lookups. The image includes `hvac`, which those lookups
  need on the controller (the executor); a custom image needs the `vault` extra. That token can sign
  more certificates until it expires, and any playbook in the change can use it: give the role an
  exact-path read policy and a short TTL. Off by default.

**Kubernetes.** OpenBao's `kubernetes` and `jwt` auth methods take the same login body. Set
`FERRY_OPENBAO_AUTH_MOUNT=kubernetes` and point `FERRY_OPENBAO_JWT_FILE` at the service account
token.

The apply gates run before any credential is minted, so a refused apply costs no OpenBao login and
no certificate.


### SSH key types

The key ferry generates has to be a type the SSH CA's role signs, so it is configuration, not code.
`FERRY_OPENBAO_SSH_KEY_TYPES` is a comma-separated list, preferred first (default `ed25519`, which is
what ferry always used):

- The service generates the **first** type for its own plan/apply/drift jobs.
- `GET /api/version` advertises the list, and `ferry run` generates the first type it knows.
- The run API accepts **any** listed type from `ferry run` and refuses others by name before
  calling OpenBao.

Known types: `ed25519`, `ecdsa-p256`, `ecdsa-p384`, `ecdsa-p521`. They are described in one place,
`src/ferry/sshkeys.py` (`KEY_TYPES`); a new type, such as a post-quantum one once OpenSSH and
OpenBao sign it, is one entry there plus its tests.

Moving a CA to a new type without an outage:

1. Let the CA role sign both types (OpenBao: `allowed_user_key_lengths` lists both).
2. Set `FERRY_OPENBAO_SSH_KEY_TYPES=<new>,<old>` and restart ferry. Jobs switch to the new type;
   operators' older `ferry run` (which doesn't read the list) still works with ed25519 if that is
   the old type.
3. Once hosts trust the new CA key and operators have upgraded, set it to `<new>` alone, then drop
   the old type from the CA role.

## The executor

A plan runs the change's own playbooks, and a playbook can run code on the controller: lookups,
`delegate_to: localhost`, `check_mode: false` tasks, plugins in the repository. Inside the service
process, that code could read the App key or GitLab token, the webhook secret, the workload
identity token and the state file.

With `FERRY_EXECUTOR_SOCKET` set, `ferry serve` does not run Ansible itself. `ferry executor` does,
as another user in its own container that mounts none of those secrets.

Set up:

- Run the same image with the command `executor`, as uid 10002.
- Share two directories with the service: the work directory (read-only for the executor) and the
  socket's directory.
- Set `FERRY_EXECUTOR_SOCKET` to the same path in both containers.
- Set `FERRY_EXECUTOR_MUST_NOT_READ` in the executor to a colon-separated list of the service's
  secret paths. The executor refuses to start if it can read any of them, or if it runs as root.
- Mount `known_hosts` in the executor.

How it works:

- Per job, the service sends the `ansible-playbook` arguments, the job's own environment (never the
  service's) and the contents of the job's credential files. The executor writes them into a
  private per-job directory, runs the play, streams the output back and deletes the directory.
- As its container's PID 1, the executor kills every other process in the container after each
  job. It also binds its socket again if a playbook replaced it. Nothing a playbook leaves behind
  sees the next job's credentials.
- The playbook can still read the job's own SSH key, certificate and vault password. It needs
  them. This is inherent.

Why a second container and not a second user in the same one: switching users needs root or
`CAP_SETUID` in the service's container, and the secret files would still sit on the same
filesystem. A second container needs no privileges, and the secrets are not there at all. A pod or
job per run would also work, but the service would then need the right to create pods or submit
jobs, which is a bigger grant than the one it protects.

In the [local lab](../deploy/local/README.md), `lab.sh evil` and `lab.sh leakcheck` run a hostile
plan and show what it could read.

## Collections

If the change has a `requirements.yml`, ferry runs `ansible-galaxy collection install` before the
play:

- In the executor when there is one, into its own cache (`FERRY_EXECUTOR_COLLECTIONS`). Otherwise
  in the service.
- With a minimal environment: no `FERRY_*` variables, no tokens, a throwaway `HOME`.
- With a hard timeout (`FERRY_GALAXY_TIMEOUT_SECONDS`, default 300).

`FERRY_GALAXY=skip` never reads `requirements.yml`, for images that ship their collections.
`FERRY_GALAXY_SERVER` pins the Galaxy server and refuses requirements that name URLs, git, files
or another `source:`. Cache entries unused for `FERRY_COLLECTIONS_MAX_AGE_DAYS` (14) are pruned.
Git fetches have their own timeout (`FERRY_GIT_TIMEOUT_SECONDS`, default 300).

### Keep the cache across restarts

Set `FERRY_EXECUTOR_COLLECTIONS` to a directory on storage that outlives the executor's container,
writable for its user. The default is under `$TMPDIR`, so it is usually gone after a restart. Then the
first job installs everything again, and every plan and apply fails while the source is down.

With a lasting directory, only the first job with a new `requirements.yml` needs the source. ferry keeps
one entry for each exact content of the file and prunes it by last use, as above. Give each executor its own
directory. Without an executor the cache is in `FERRY_WORKDIR`.

Playbooks run as the same user, so a hostile plan could change cached collections, and they now outlive
a restart too. If you suspect one, stop the executor and empty the directory.

### Without Ansible Galaxy

When Galaxy is down, or you don't want to depend on it, take the collections from Git:

```yaml
# requirements.yml
collections:
  - name: https://github.com/ansible-collections/community.docker.git
    type: git
    version: ade613b433b4511d918141ad926b88b5c623a207 # 5.4.2
  # community.docker depends on this one
  - name: https://github.com/ansible-collections/community.library_inventory_filtering.git
    type: git
    version: 5f70dd8678885157cb186e8b64382a30cab3e12f # 1.1.5
```

- **Pin the commit, not the tag.** A tag can be moved. `git ls-remote URL 'refs/tags/5.4.2*'` shows the
  commit; for an annotated tag it is the line that ends in `^{}`.
- **List every dependency too**, also those of dependencies. They are under `dependencies:` in the
  collection's `galaxy.yml`. `ansible-galaxy` asks Galaxy for one that isn't listed, and fails if it is down.
- **Leave `FERRY_GALAXY_SERVER` unset.** With it, ferry refuses Git sources.
- The executor needs `git` and has to reach the Git host. ferry's image has `git`. Without an executor, the
  same holds for the service.

## Webhook intake

**GitLab timing.** The handler allows four seconds in total for access checks, including
identifying the bot or looking up an MR author and checking a different pusher. If access
cannot be established in time, ferry answers with a refusal (HTTP 202), queues nothing
and tries to post the reason. A late lookup cannot start a job. Comment again to retry.

For an authorized request, ferry answers before checking a command against the live MR,
posting the ack or sending statuses. Look for the ack or refusal on the MR. A full queue
at admission still returns 503. If the queue fills after the response, ferry tries to
post a refusal instead. If ferry is killed between the answer and the ack, or GitLab stays down after
receipt, the MR says nothing: no ack within a minute means comment again (check the job history first).
GitLab does not send a failed delivery again by itself.

An automatic plan whose access check timed out leaves a note on the MR too, with the command to run.

**Authentication.** GitHub deliveries are verified by HMAC signature. GitLab deliveries carry the
secret token in a header, compared in constant time.

**Replays.** A delivery is a duplicate if its id or its exact body was seen before. The delivery id
is not covered by GitHub's signature, so the id alone cannot identify a replay. Seen deliveries are
kept in the state file for 7 days, across restarts. Comment commands are also deduplicated on the
comment or note id, so a comment re-encoded under a fresh delivery id still runs at most once.

Named projects keep separate signed plans and share an aggregate inventory apply status. Bare
apply requires every affected automatic project; a missing or stale plan refuses the batch.
Affected manual projects without trusted current-head plans are omitted with explicit plan
commands, but keep the aggregate gate closed. A selected manual plan still has to pass
configuration, scope, age, applicability and all other prechecks before any selected apply runs.
Execution follows project YAML order across inventories, then inventory order within each project.
See [named playbook projects](concepts.md#named-playbook-projects) for scope rules and limits,
lock retention, drift across all enabled projects and the exclusion of named projects from catch-up tracking.

**Redeliveries.** If ferry fails while it handles a delivery and no job was queued (the code host's API was
down during the access check, for example), it forgets the delivery. Redeliver it from the webhook's page
on the code host while the event is younger than `FERRY_WEBHOOK_MAX_AGE_MINUTES`, or comment again. This
also holds on GitLab, where ferry may have answered 202 before the failure: the note on the MR tells you.
If ferry is killed at that moment, the delivery still counts as seen: comment again. A comment that ferry
has refused stays refused, also when the reply couldn't be posted (the log has it then).

**Repeated plans.** While a plan is queued or running, another request for the same change
and head with identical playbook, limit, tags and skip-tags shares it. A whole-change plan covers a single
inventory, not vice versa. A comment gets a link to the existing acknowledgement instead of
a second job, and the job history keeps the first requester. If the shared plan ends without planning
what was asked for (automatic plans were switched off while it waited, or it stopped at another
inventory's lock), ferry queues the request as its own job. If it fails with an error, the linked
comment says so: ask again. Once a plan has posted a result, a new request is a new job. So is one
after an overlapping apply, unlock or different plan, and one whose link can't be posted. Apply
requests are never combined.

**Stale events.** Events whose own timestamps are older than `FERRY_WEBHOOK_MAX_AGE_MINUTES` (10)
are refused, close events included. A replayed close would otherwise free a reopened change's
locks. Timestamps more than 5 minutes in the future, and events with no readable timestamp, are
refused too. The cost: a manual redelivery more than 10 minutes late is refused. Comment again
instead.

**Limits.**

| Limit | Value |
|---|---|
| Request body | `FERRY_MAX_BODY_BYTES`, default 1 MiB. Larger bodies get 413. Chunked bodies get 411. |
| Socket read and write timeout | 15 seconds |
| Concurrent connections | 32 |
| Queued jobs | 50. Beyond that, webhooks get 503 and the delivery can be retried. |

Refused deliveries are counted in `ferry_webhook_rejected_total` by reason. See
[Operations](operations.md#metrics).

## Commit statuses

With `FERRY_COMMIT_STATUS=1`, ferry posts commit statuses on the change's head, one pair per
inventory:

| Status | pending | success | failure |
|---|---|---|---|
| `ferry/plan: <inventory>` | Queued or running | The plan is clean, no host is affected, or no host matched | Not clean, refused, or not run |
| `ferry/apply: <inventory>` | Planned and not applied yet, queued, or running | Applied, or nothing to apply | The apply had failures, was refused (`refused: <reason>`), or didn't run (`not run: ...`, `canceled` on GitLab) |

With [audit pages](audit.md#from-the-first-comment-on-the-jobs-page) on, every status links its job's page, and a
finished one the record of its inventory. "Applied, but not all of it was saved" links the job's page.

An apply that ends without applying never leaves its status pending or running. A refused apply
fails its status with the same reason as the comment, and inventories a bare apply didn't reach
are `not run`. Apply again once the reason is fixed: the next apply sets the status again.

**Nothing to apply.** An inventory whose plan matched no hosts (no host in the change's scope,
or an inventory with no hosts at all) gets `success: nothing to apply` when it is planned, and a bare
`/ferry apply` skips it instead of checking its apply rules. It is skipped only if that plan is of the
head being applied and of the current `ferry.yaml`; otherwise it is checked as usual. Named
(`/ferry apply <inventory>`), it is always checked.

The `queued` status needs to know the inventories, so it starts after the first job has read
`ferry.yaml` (or when the command names one).

A new push has no statuses until ferry plans it. So a required `ferry/apply: <inventory>` blocks
the merge until that exact head is applied.

- **GitHub:** add the status to the branch's required status checks (ruleset or branch
  protection), and give the App **Commit statuses: write**.
- **GitLab:** with "Pipelines must succeed", the pending `ferry/apply` status holds the merge until
  the apply succeeds. ferry's Developer token is enough.

ferry's own statuses never block ferry's own apply. On GitHub, checks and statuses posted by
ferry's App are ignored by the merge-rule gate. On GitLab, a "pipeline must succeed" blocker is
ignored when every status that is not green is a `ferry/` status posted by ferry's own account. A
status with ferry's name from anyone else counts like any other.

Without the permission, ferry logs once and carries on without statuses until it is restarted.

## HTTP endpoints and edge routing

The service has one listener, plus an optional second one for [audit pages](audit.md)
(`FERRY_AUDIT_PORT`). Without it, all paths are on the same port.

| Path | Method | Authentication | Purpose |
|---|---|---|---|
| `/webhook` | POST | Webhook signature or secret token | Code host events |
| `/api/version` | GET | None | Package version, API integer and capabilities; see [API compatibility](api.md) |
| `/api/runs` | POST | Identity JWT | Start an [operator run](run.md). Answers 404 unless the run API is enabled. |
| `/api/runs/{id}/lease` | POST | Identity JWT | Renew a run's lease |
| `/api/runs/{id}/finish` | POST | Identity JWT | Finish a run |
| `/healthz` | GET | None | Queue depth, the last job, and the switches |
| `/metrics` | GET | None | Prometheus metrics |
| `/jobs` | GET | None | Active service jobs and history, `?limit=N` for history (default 50, at most 200) |
| `/runs/{id}` | GET | Forward-auth proxy header | An [audit page](audit.md) (with `FERRY_AUDIT_DB`); `/runs/{id}/record.json`, `events.jsonl`, `output.txt` |
| `/runs/job/{id}` | GET | Forward-auth proxy header | [One plan or apply](audit.md#from-the-first-comment-on-the-jobs-page) from the queue to its end, with its run; `/runs/job/{id}/{run}`: one run of several, while it goes on |
| `/runs?repo=&pr=` | GET | Forward-auth proxy header | Every recorded run of a change |

**`/healthz`, `/metrics` and `/jobs` are unauthenticated.** They contain no secrets and no error
text, but they are internal. For a refused or failed job, `/jobs` has a
[`cause`](operations.md#why-a-job-was-refused-or-failed) from a fixed set. Never route them publicly. Scrape them from inside the private
network.

`/jobs` is a summary, not an audit trail. [RFC 0001](rfcs/0001-audit-trail.md) proposes an
authenticated audit API under `/api/v1` that would replace it, with this
[OpenAPI contract](api/audit.openapi.yaml). Neither is implemented yet.

At the public edge, allow only:

- `POST /webhook`, restricted to the code host's source addresses where you can, and
- `GET /api/version` for credential-free compatibility discovery.
- `POST /api/runs` and `POST /api/runs/{id}/lease|finish`, if operators reach the service that way.

Audit pages (`/runs`) go only through your login proxy, best on their own listener
(`FERRY_AUDIT_PORT`) that nothing else can reach; see [audit pages](audit.md#access).

Deny every other path and method. Do not expose the backend port directly. The split has to be
enforced in your ingress or reverse proxy. The Nomad
example has an explicit path allowlist.

## Deployment examples

- **Nomad:** [`deploy/nomad/ferry.nomad.hcl`](../deploy/nomad/ferry.nomad.hcl) is a starting point:
  the service and the executor as two tasks in one group, sharing the allocation directory.
- **Kubernetes:** run the executor as a sidecar in the same pod (an init container with
  `restartPolicy: Always`, see [stopping](#stopping-the-service)), with the work directory
  and the socket directory as shared volumes. The repository has no manifest for this yet.
- **Local lab:** [`deploy/local/`](../deploy/local/README.md) runs the whole setup in containers on
  one machine.

## Run-only service

To run the CLI service before a GitHub App exists, explicitly set `FERRY_MODE=run-only`.
Omitting App variables never selects this mode. It has no `/webhook` route (404), code-host API
client, webhook worker, scheduled drift or webhook secret. The operator API, lease cleanup,
`/healthz`, `/metrics`, `/jobs` and apply switches remain available.

```bash
export FERRY_MODE=run-only
export FERRY_RUN_REPO_URL=https://github.com/example/playbooks.git
export FERRY_RUN_REPO_TOKEN_FILE=/run/secrets/repository-read-token
export FERRY_DEFAULT_BRANCH=main
export FERRY_LOCK_DB=/var/lib/ferry/state/locks.db
export FERRY_RUN_OIDC_ISSUER=https://identity.example.com
export FERRY_RUN_OIDC_AUDIENCE=ferry-operators
export FERRY_RUN_ALLOWED_SUBJECTS=operator-example
export FERRY_OPENBAO_ADDR=https://bao.example.com
export FERRY_OPENBAO_JWT_FILE=/run/secrets/workload.jwt
ferry serve
```

Use a fine-grained repository token with **Contents: read** on only this repository. It is read
from the file on every fetch; rotate it by replacing the file. No token in the URL or argv.
`FERRY_RUN_REPO_URL` must be HTTPS without embedded credentials, query or fragment.
`FERRY_DEFAULT_BRANCH` is mandatory: configure the repository's actual default branch, and keep
it synchronized if renamed. Startup fetches that branch and validates its `ferry.yaml`; every
new run fetches it again. Missing settings, unreadable/empty token files, missing or invalid
configuration and inaccessible branches fail closed. Nonzero `FERRY_DRIFT_INTERVAL_HOURS` is
refused in this mode. Unset webhook/App/GitLab settings, `FERRY_VCS` and
`FERRY_EXECUTOR_SOCKET`, and omit `--vcs`: run-only refuses conflicting settings rather than
silently disabling PR intake. Startup retries transient git/network and 5xx failures using
`FERRY_STARTUP_ATTEMPTS`; authentication and missing-repository failures remain fatal.

All [operator authorization](run.md#authorization) is unchanged: fixed issuer/audience JWT
verification, subject/group allowlists **and** default-branch `run_allowed`, default-head-only
apply, shared SQLite locks, apply switches and bounded certificate signing. Configure the
same narrow CLI SSH role/principal and OpenBao workload identity as for App mode.

**Threat model:** the read token grants no comments, PR or signing authority and is used only
for the trusted branch checkout. Repository writers can change authorization on that branch;
protect it as in webhook mode. The configured repository URL/branch and service operator are
trusted. A stolen operator identity still needs both allowlists; the resulting certificate
remains powerful and cannot be revoked by finishing a lease. Never expose `/jobs` or `/metrics`
publicly, and do not mount the read token on operator workstations. Run-only does not execute
playbooks in the service; `ferry run` executes locally. Existing stale drift locks are retained,
not silently released: verify old execution has stopped before migrating a state file.

### Direct startup from OpenBao (no wrapper)

Set these on the service and start `ferry serve` directly; no rendered secret files or
login wrapper script is needed (keep the normal repository, App ID and state settings):

```bash
FERRY_OPENBAO_ADDR=https://bao.example.com
FERRY_OPENBAO_JWT_FILE=/run/secrets/workload.jwt
FERRY_GITHUB_APP_KEY_OPENBAO=secret/data/ferry#app_key
FERRY_WEBHOOK_SECRET_OPENBAO=secret/data/ferry#webhook_secret
# GitLab instead of the App: FERRY_GITLAB_TOKEN_OPENBAO=secret/data/ferry#gitlab_token
```

Do not also set the corresponding inline or `_FILE` source. These values stay in service
memory, never on disk or in job environments. Restart to pick up rotated KV values for
these startup secrets. The two S3 keys have separate [refresh rules](s3.md#rotate-s3-credentials).
Use the separate executor to isolate playbooks from the service process and workload JWT.

## Stopping the service

### First upgrade from 0.17.5 or earlier

**Breaking: pause new requests, operator runs and schedules.** Let accepted requests finish
entering the queue. Check the old service below and wait for all work to finish. Stop the old
service before starting the new one. **Do not use `/jobs` to decide when to stop:** it lists
finished jobs only on 0.17.5.

On 0.17.5, run **one** of these read-only checks in the old service container. Set `NS` and
`POD` to its namespace and pod name (adjust `-c ferry` if renamed), or `CONTAINER` to its
Docker name. The image includes Python and SQLite.

```sh
kubectl exec -n "$NS" "$POD" -c ferry -- python -c 'import os,pathlib,sqlite3; db=sqlite3.connect(pathlib.Path(os.environ["FERRY_LOCK_DB"]).resolve().as_uri()+"?mode=ro",uri=True); print(db.execute("SELECT id,action,result FROM jobs WHERE result IN (?,?)",("queued","running")).fetchall())'
docker exec "$CONTAINER" python -c 'import os,pathlib,sqlite3; db=sqlite3.connect(pathlib.Path(os.environ["FERRY_LOCK_DB"]).resolve().as_uri()+"?mode=ro",uri=True); print(db.execute("SELECT id,action,result FROM jobs WHERE result IN (?,?)",("queued","running")).fetchall())'
```

`[(2, 'apply', 'running')]` means job 2 is still running. **Wait and repeat for any rows.**
Only a successful `[]` means no recorded queued or running jobs. An error or missing output
is not an empty list. On older versions, do not assume the same schema or tracking.

**An empty list alone is not proof.** History can be trimmed or a job can fail to record.
Check the queue in `/healthz`, reconcile accepted commands with final results on the change,
and confirm the executor and scheduled work are idle. If you use `ferry run`, wait for each
operator's local process to finish; its lease is separate. If you cannot account for all work
or prevent new starts, do not roll out.

Once idle, use `spec.strategy.type: Recreate` on Kubernetes (remove `rollingUpdate`).
After the replacement owns the state file and finishes recovery, resume intake and schedules.
Check for missed commands and comment again; neither forge automatically replays them.

`Recreate` prevents overlap; it doesn't let the old executor finish. Changing the new pod's grace
period cannot protect the old pod. In a Kubernetes trial, stopping the old pod during an apply
produced “connection closed mid-job” and left work unfinished. With a rolling update the new
service reported the job stopped while it was still running: the old version takes no ownership
lock. If interrupted, inspect the hosts and plan again before retrying an apply.

### Upgrade from 0.18.0 or 0.18.1

Pause intake, schedules and new operator runs; reconcile accepted requests and wait for the
owning service's `active: []` plus independent operator runs to finish. Stop every old copy
before starting the replacement. Those versions open and migrate databases before claiming
ownership, so do not overlap them with the replacement. Keep the whole state directory,
including any audit `-wal` and `-shm` files; never delete sidecars to force startup.
The replacement claims ownership before opening or migrating either database. SQLite recovers
committed audit WAL data and switches audit storage to the DELETE rollback journal. If another
reader prevents that transition, startup fails closed: stop the reader and retry. No configuration
or plan-digest change is required. Back up databases only while stopped or with SQLite-aware tools.

### Shutdown from 0.18.0 onward

From 0.18.0 on, `GET /jobs` shows queued and running service jobs in [`active`](operations.md#job-history).
After pausing intake and schedules and letting accepted requests enter the queue, wait for
`"active": []` on the owning service. A missing field, `null` or a failed request is not an
idle signal. Check operator `ferry run` processes separately.

On SIGTERM (`docker stop`, a rolling update, a drained node) ferry lets the job that is running finish
and report, then exits. A second SIGTERM changes nothing. In the meantime:

- **Queued jobs don't start.** Their acks say so at once, with the command to comment again. Nothing is
  replayed after the restart, except the unlock of a change that was closed or merged.
- **Webhooks get 503.** A push or comment in that time is not acted on, and neither GitHub nor GitLab
  sends it again by itself. Comment again once ferry is back.
- **Everything else keeps answering:** health, metrics, audit and live pages, and the lease renewals of
  `ferry run`. New operator runs are refused.

**Set the grace period. The defaults are too short for most jobs:** when it ends, the runtime kills ferry
and the playbook with it, possibly in the middle of an apply. The next start then says on the change
that the job "may have stopped part-way", unless its result was already posted. Take your longest job (`/jobs` shows the seconds) plus a
minute. A job that hangs uses all of it, so set `FERRY_JOB_TIMEOUT_MINUTES` below it; without that there
is no limit on a job.

| Runtime | Default | Set |
|---|---|---|
| Docker | 10 seconds | `docker stop -t 1800`, or `docker run --stop-timeout 1800` |
| Compose | 10 seconds | `stop_grace_period: 30m` on ferry and the executor |
| Kubernetes | 30 seconds | `terminationGracePeriodSeconds: 1800` |
| Nomad | 5 seconds | `kill_timeout = "30m"` on both tasks, and `max_kill_timeout` (default 30s) at least that in the client agent's configuration |

**The executor** must outlive the service. On SIGTERM it finishes the playbook it is running and exits,
so a job that still needs it for another inventory ends with an error. In Kubernetes, containers of a
pod get SIGTERM together: run the executor as a sidecar (an init container with `restartPolicy: Always`),
which is stopped after ferry. The sidecar shares the pod’s grace period (30 seconds by default);
it gets no separate grace period. The Nomad example does the same with its `lifecycle` block. With Docker,
stop ferry first (Compose: `depends_on` the executor).

**The following file-ownership rules apply to local-state mode.** For shared S3
ownership and private working copies, see [S3 service mode](s3.md).

**One state file per repository.** Two services can share a directory if each has a distinct
`FERRY_LOCK_DB` file. Share the whole directory, not just the database, between replacements:
the lock lives on `<state file>.owner`. After a crash the file can remain; the kernel releases
the lock. Don't remove the file. A lock error stops startup.

**Ownership covers all database access.** A replacement waiting for `<state file>.owner`
opens neither state nor audit storage, including schema migrations and operator lease tables.
Health and version keep answering; health reports `standby: true` and `queued: null`.
`/jobs`, webhooks, every operator-run route and audit pages return 503. Metrics report
`ferry_standby 1`; database-backed gauges and queue depth are omitted, not reported as an idle zero.
After claiming ownership, the replacement initializes the stores, recovers interrupted jobs
and live pages, then enables work. This applies to GitHub, GitLab and run-only services.

Shutdown joins workers, schedules, lease cleanup and both listeners' handlers, including live
streams, then closes the audit connection before releasing ownership. Open requests get five
seconds, then ferry disconnects their clients, so a slow client can't hold up a stop. A live page
that waits for events ends at its next event or heartbeat (every 15 seconds). There is no overall
limit: ferry waits for the running job, and for a request that is still calling the code host or
OpenBao, because both may use the databases. The runtime's grace period is the outer limit, and a
forced termination can interrupt work.
Each audit database belongs to exactly one state file: do not share one audit path between
services with different `FERRY_LOCK_DB` paths. The owner file is advisory; it cannot stop other
SQLite clients that ignore it, or detect ownership lost through filesystem eviction/reconnect.

`ferry run` talks to the service API and opens neither database. `ferry switch` changes only
switch files in local-state mode and opens neither database. In S3 mode it writes
the [shared switches object](s3.md#freeze-work-across-all-copies). Standalone GitHub `plan`, `apply` and `unlock`
claim the same owner file before opening their lock store and refuse while a service owns it;
use a separate state file for an independent CLI driver. GitLab's CI driver uses code-host tag
locks, not SQLite. Never inspect an active service's databases with an independent SQLite reader;
use its HTTP endpoints, or stop it first.

**Keep the state file on local storage used by only one machine.** Network drives are unsupported
even if locking seems to work: ferry can't tell if two machines got the same lock.
On Linux, ferry warns at startup on recognized network filesystems. Silence does not prove storage is local:
overlay or CSI volumes can hide the underlying storage.

**If a replacement waits**, check the service log for “another ferry still works on this state file”.
Health checks can pass while webhooks and new runs get HTTP 503. Look for `standby` in
`ferry_webhook_rejected_total`. Check which instance owns the file and let its job finish.
Comment again once the replacement has taken the lock and finished recovery.

### Liveness and readiness

Use `GET /healthz` for liveness: a standby is a healthy process and answers 200.
Use unauthenticated `GET /readyz` for readiness and load-balancer routing on the webhook
port. It answers 200 only while webhook admission is open; stopping, standby, or
unavailable S3 ownership answers 503 with the same fixed words as webhook intake.
Neither endpoint exposes storage errors. Route webhooks only to ready copies: GitHub
and GitLab do not automatically deliver a refused webhook again.

For S3 setup, strict execution and certificate guards, outage handling, takeover,
credential rotation and recovery scans, see [S3 service mode](s3.md). Healthy
state saves and lease renewals do not by themselves close webhook admission.

### S3 apply dispatch

See [dispatch and certificate guards](s3.md#before-ansible-or-certificate-issuance).

### S3 outages and takeover recovery

See [S3 outages](s3.md#during-an-s3-outage) and [crash recovery](s3.md#after-a-crash-or-takeover).
