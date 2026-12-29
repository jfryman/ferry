# Terminology

- **Plan**: `ansible-playbook --check --diff --limit <scope>` on an MR, posted as a comment with a hidden marker.
- **Marker**: `<!-- ferry:plan|apply {json} -->` in ferry's own comment; the plan record apply checks.
- **Scope**: the hosts/groups an MR's changed files affect; becomes `--limit`. "everything" = no limit.
- **Clean plan**: ansible rc 0/2 and every host ok or changed (none failed, unreachable or blocked).
- **Blocked host**: a host whose guard task failed with the busy marker (`FERRY_HOST_BUSY: ...`).
- **Inventory lock**: held from plan until the MR/PR merges or closes. Under CI it's a `ferry-lock-<inventory>` tag; under `ferry serve` it's a row in the service's SQLite file.
- **Drift**: check-mode changes on the default branch; `ansible_drift_changed_tasks > 0`.
- **Driver**: what calls the engine: the CLI under GitLab CI, or `ferry serve` (webhook service).
- **Backend**: a `VCSBackend` implementation (GitLab, GitHub).
- **Audit record / audit page** (#152): one plan's or apply's immutable record (header, roll-up, every task result with its full diff, raw events + stdout), stored insert-only in `FERRY_AUDIT_DB` and served at `<FERRY_AUDIT_URL>/runs/<run id>`. Run id = a ULID. Integrity: sha256 over the canonical JSON (`record.json`), a seal (HMAC under a key from the webhook secret), and `audit: {id, sha256}` in the comment's signed marker.
- **Job page** (#198): `/runs/job/<id>`, one plan's or apply's link from its first comment on: waiting, preparing, the reason it ended without a run, its run while it goes on, and how the job ended (which the run doesn't know). Not a record.
- **Executor**: `ferry executor`, which runs the playbooks for `ferry serve` as another user or container.
- **Plan rule**: plans run automatically only for authors and pushers with write access. Anyone else needs `/ferry plan`.
- **Plan limit**: `/ferry plan --limit PATTERN` (#102). Ansible resolves the pattern; the marker keeps `user_limit` (the pattern) and `run_limit` (the exact `--limit` used). Apply uses `run_limit`, never a limit of its own. Hosts it leaves out are **excluded**, not unreachable.
- **Report** (#146): the change-first plan/apply output (`ferry/report.py`). The comment holds the verdict, Unexpected, the deduplicated changes, cohorts and scope; the **full report** (every task result of every host) is published next to it (GitHub check run, GitLab upload) and linked.
- **Class**: a host's machine class, the first `report.classes` inventory group it is in, else `unclassified` (a pet). Without `report.classes`, the host's smallest group among the planned hosts.
- **Change** (report): one task (role + task name, host name masked) with one outcome (changed/failed/unreachable/blocked). Its **variants** are the distinct diffs; hosts with the same diff share one.
- **Fingerprint**: hash of a result's rendered, redacted diff (or note). Single-host variants that are equal once the host's own name is masked (`⟨host⟩`) are merged.
- **Expected**: the roles/hosts/groups the change's files touch (`Scope.roles/hosts/groups`), or the PR description's `ferry-expect:` line, which replaces each key it names and can narrow `classes`.
- **Unexpected**: failed/unreachable/blocked; outside the expected classes; not from this change (drift, side effects); divergent (differs from the class majority); gap (missing on class peers). Ranked in that order.
- **Cohort**: hosts of one class with identical plans (same changes, same variants, same state).

After a failed drift run, Ferry lists the playbook's intended hosts without
running tasks. Hosts absent from the result are marked `not_reached`, without
a new per-host drift timestamp. If listing fails, coverage is `unknown`.

Block code – public random eight-hex identifier for one current inventory block; required for human release, never authorization.
Completion evidence – Ansible ending and final callback stats (or an untouched pre-task file), independent of playbook success or host quietness.
