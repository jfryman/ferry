# Lode map

- [summary.md](summary.md): what ferry is, current state, module shape
- [decisions.md](decisions.md): design decisions and why
- [terminology.md](terminology.md)
- [practices.md](practices.md): how to change, test, merge, release; image CI
- `tmp/`: session scratch (git-ignored)

Deferred hosts + catch-up (#154): contract parsing `results.parse_defer`, plan/apply in `engine.py`,
catch-up job/scheduler `Service._catchup*` + `state.defer_*`, audit follow-ups `AuditStore.add_followup`;
docs/concepts.md "Deferred hosts"; tests/test_defer.py, tests/test_catchup.py.

Webhook intake (#93, #137, #87): `Service._take`/`_screen*` (before the answer), `src/ferry/intake.py` (`Inbox`: the saved
events and their thread), `Service._act` and what it calls (after it), `state.intake_*`; tests/test_intake.py,
tests/test_stale_approvals.py; docs/serve.md "Webhook intake".

Audit pages (#152): `src/ferry/audit.py` (store, record, renderer, auth), served by `service.py`
(`_audit_get`, `make_audit_handler`), recorded by `Engine._audit`; docs/audit.md.

User-facing behavior is in `docs/` (map in the top-level README): gates, locks and drift in
`docs/concepts.md`, the threat model in `docs/security.md`, settings in `docs/configuration.md`.
Rules for coding agents are in the top-level `AGENTS.md`.
- `deploy/local/README.md`: the local lab (full service loop, OpenBao, SSH certificates), how it maps to production, things to try
- `CHANGELOG.md`: release notes per version
- `.github/workflows/`: `ci.yml` (tests), `image.yml` (multi-arch image to GHCR)

- [operator-runs.md](operator-runs.md): operator identity, shared lease locks, credential and audit boundaries

Live run view (#156, 0.17.0): `src/ferry/live.py` (model, patches, `LiveRun`, `LiveHub`, pages),
`src/ferry/static/live.js` (the page script), producer seam `runner.EventTail` / `AnsibleRunner.on_event`
and the executor's `{"ev"}` lines, engine `_live_begin`/`_run`/seal in `_audit`, service `JobLive` (ack
link) and `_live_events` (SSE); tables `live_runs`/`live_events` in `audit.py`; tests/test_live.py;
docs/audit.md "While the run happens". Design + "As built": `docs/design/live-run-view.md`, replay
prototype `docs/design/live-run-prototype/`.

A job's own page (#198): `src/ferry/job_page.py` (`JobPage`, its pages), `LiveHub.open_job`/`job`/`job_stream`, table
`live_jobs` in `audit.py`, service `_open_page`/`_page`/`_settle`/`_end_page`/`_find_page`/`_recover_pages`/`_status_link` and `_job_page` (HTTP);
tests/test_job_page.py; docs/audit.md "From the first comment on".

- [inventory-blocks.md](inventory-blocks.md): completion evidence, durable quarantine, exact-block codes and release gates
