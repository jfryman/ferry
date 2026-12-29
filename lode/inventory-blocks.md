# Inventory blocks after cut-off applies

Up: [summary](summary.md) · [map](lode-map.md) · Across: [operator runs](operator-runs.md)
Down: [recovery runbook](../docs/operations.md#inventory-blocked-after-a-cut-off-apply)

## Contract

`InventoryBlocks` owns durable running, result and block evidence outside bounded job history.
An apply's inventory blocks if Ansible was stopped/killed or its ending cannot be verified.
Normal task failures that reached final callback stats do not block. A pre-task error can end
without stats only when the initialized empty callback file remained untouched. Missing,
truncated or replaced callback evidence fails closed. Completion is independent of task success.

Operator finish accepts optional boolean `ended` (API 7, `run.ended`): false blocks; an older
client's `ok=false` without `ended` blocks conservatively. The block is saved before the operator
lock is released. New runners record the ending; an older executor needs intact final stats.
The runner-return boundary saves completion and retires running before publication. A failed
save retains running evidence. `apply_tracked` shares the running-job write; legacy rows are
scanned only at startup, never by a concurrent admission thread.

## Exact-block human recovery

Each newly set block gets a public random eight-hex `code`, new even for a reblocked run.
Startup assigns missing codes without moving the original cut-off time. Codes do not authorize
anything. Comment releases require `/ferry release INVENTORY CODE REASON` on an open change,
with apply access, human-account checks, inventory allowlist, reason, deadline and idle rules.
In run-only mode: `ferry run --release INVENTORY --code CODE --reason TEXT`, optionally
`--unverified`; global and inventory operator identity checks apply. API 9 `run.release_code`
negotiates code-bearing release. Webhook mode has no operator release route.
A default-branch `apply.release_allowed` roster adds a gate to both paths without
changing automatic reconciliation. Code-host logins and typed OIDC claims never match
across channels. Omitted preserves legacy admission; an empty roster disables manual release.

Only the selected current code is released. Missing/wrong codes show the current copyable
command. A retained older released code identifies a gone block, not a replacement. The first
word after an inventory is explicitly the code; a hex-looking reason goes after the current
code. Audit entries carry code and run id. `/jobs` shows inventory, code, run, job and time;
Prometheus keeps only the unlabelled inventory-block count, never code labels.

An exact trusted clean late result can clear its run independently of human release. Unlock,
change closure, lock takeover and history pruning do not clear inventory blocks. A new plan is
still possible while blocked; older plans remain invalidated by the cut-off apply.

## Source and verification

- `src/ferry/inventory_blocks.py`: evidence, startup recovery, code selection, release gates.
- `runner.py`, `executor.py`, `operator.py`, `results.py`: Ansible completion evidence.
- `runs.py`, `service.py`, `cli.py`, `api.py`: operator/comment entry points and diagnostics.
- `tests/test_inventory_block_{endings,tracking,publication,operator_release,codes}.py`:
  process interruption, two-thread tracking, early persistence, identity and exact-block recovery.
- Existing block/revision tests cover persistence, late results, release gates and retention.

Ansible ending does not prove remote tasks are quiet. Lost connections, task `timeout:` and
unawaited `async` remain an open quarantine-scope decision; see the runbook's known limits.

Every release has a distinct `release_id` and audit event key. Reblocking the same run never
overwrites a pending or archived explanation of an earlier release; both follow-ups are retried.

A blocked due catch-up moves pending hosts' `next_check` by the configured retry interval
(at least 60 seconds), as a locked inventory does. It does not flood history on every tick.

Cut-off result comments and restart notices include the current code-bearing release command.
A blocked inventory stays on the job overview with its recovery reason and record link, rather
than redirecting to a record that omits the job's recovery state.

## Known limits

Without an executor, ferry's in-process watchdog dies with ferry; Ansible can outlive the job limit.
Versions without this feature ignore saved blocks on downgrade. A catch-up apply left unfinished
by 0.18.2 has no persisted dispatch record and is not recognized on upgrade. The runbook names
lost connections, task-level `timeout:` and unawaited `async` as open scope, not as safe endings.
