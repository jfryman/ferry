# Audit pages

`ferry serve` can keep a permanent, immutable record of every plan and apply it runs, and serve
each one as a page. The plan or apply comment links it ("🔒 **Audit:** `<url>/runs/<id>`"), so
the link alone is the audit record: what ran, on which commit, for whom, and every result.

What gets a record: every plan that ran Ansible and every apply that ran. Refusals and plans with
nothing to plan (no host in scope) run nothing and get no record; their comment says so.

Off by default. Turn it on with `FERRY_AUDIT_DB` and `FERRY_AUDIT_URL`
([configuration](configuration.md#audit-pages)).

Without them there is no live view either; ferry says so once in its log when it starts.

## From the first comment on: the job's page

Every plan and apply has **one link that works from its first comment on** (#198), and every
[commit status](serve.md#commit-statuses) of the job carries it:

```
⏳ ferry apply: `lab` @ `89a8601a` queued (job 12)

1 job(s) ahead of it.

Live: https://ferry.example/runs/job/01KCRB6T0M… (this job from here to its audit record)
```

What is behind it, in this order. The page moves on by itself, without a reload, and the address stays the
same: whoever opened it, at any time, also sees how the *job* ends, not only its run:

| While the job | The link shows |
|---|---|
| waits | How many jobs are ahead of it, and how many of those run. Never whose they are. |
| prepares | The step it is at: checkouts, collections, apply gates, hosts and lock, credentials |
| runs | The [live view](#while-the-run-happens-the-live-view) of the run. When Ansible is done it stays in view, under "Finishing", until the job is over |
| has ended | The run's record, if that says it all; else what happened, with a link to the record |

- **Several inventories** get an overview instead of the last two: one line for each, with its state and
  a link to its run, then to its record. A run opened from there (`/runs/job/<id>/<run>`) gives way to the
  overview when it is over.
- **A job that ends without a run** (refused, an error while preparing, nothing to plan, skipped, stopped)
  ends on this page with the reason that the change's comment gives, and no more than that.
- **After a restart** the link still answers, and says what the change's comment says: the result that was
  already out, or that the job may have stopped part-way. While ferry can't read the comments or can't write
  one, or can't read its state file, the page shows "Checking": the comment may be out of date then. ferry tries
  again every minute.
- **An apply of which [not everything could be saved](serve.md#commit-statuses)** ends on this page, with the
  comment's text and a link to the record. The record alone says only how Ansible ended.
- A job's id is as random as a run's (80 bits), and its page sits behind the same login and groups.

The comment is edited as often as without the link: when the job starts, when a run starts, on the first
failure (`❌ 1 host failed so far: daq-02`), and with the result, which links the record as `🔒 Audit:`. In a
job over several inventories each later run posts its own "running" comment, with the same link, and its
result replaces it. A finished status links the record of its inventory; without one, or if not everything was
saved, the job.

## While the run happens: the live view

`/runs/<id>` shows a run **while it happens** (#156), and is its record afterwards. ferry gives a run its id
just before ansible starts.

The page fills in as ansible writes its events:

- A **pinned bar**: the state (Planning, Applying), the task (`Task 10 of 50 · role: task · 4 of 5
  hosts answered`), progress, an estimate, and what needs attention (failed, unreachable, blocked
  and deferred hosts by name). When one host holds a task up well past its peers it says so:
  "waiting on pi-04 for 1m 16s, peers took ~24s".
- **Classes, not hosts**: one row per class (`report.classes` order). A class of 12 hosts or fewer
  shows every host as a chip; a larger one shows counts and names only the hosts that need a look.
- **Unexpected** first (failures with their message, changes not from this change, deferred
  hosts), then **Changes**: one collapsed row per distinct change, its coverage counting up. Each
  distinct diff is sent once; `ok` and `skipped` results are counted, not listed (they are all in
  the record).
- The page never moves what you are reading: new rows arrive collapsed at the bottom, a "N new
  changes" pill says how many are below, **Follow new changes** keeps the newest in view, and
  **Hold updates** freezes the lists.
- **The estimate** is the middle half of the wall times of the last five runs with the same action,
  inventory and scope (all hosts, or the same limit). With fewer than three it says "No estimate";
  past the range it says "Longer than usual". For an apply the task total is the approved plan's.

When the record is stored the page **seals in place**: no reload, the bar shows the verdict, the
duration and the record's sha256, and whatever you had open stays open where it was. A page opened
later is rendered by the server in that end state. Without JavaScript the page is a snapshot with
"reload to update".

How it works: the runner (or the executor, over its socket) hands each event line to one producer
per run. It redacts it exactly as the record is redacted, folds it into the page's model and writes
small page fragments to the run's **append-only stream log** (a table next to the records; UPDATE
and DELETE are refused, like the records). Every browser subscribes to that run in the service's
memory: N viewers never mean N reads of the executor or N database polls. `GET
/runs/<id>/events` is a `text/event-stream`; its event ids are the log's sequence numbers, so a
reconnect with `Last-Event-ID` resumes with nothing lost, and a page loaded mid-run continues from
the sequence it was rendered at. A comment line goes out every 15 s while the run is quiet.

Limits: `FERRY_LIVE_MAX_PER_RUN` (100) viewers per run and `FERRY_LIVE_MAX_VIEWERS` (400) in all; past
either, the stream answers 503, and the page asks again after 5 to 60 seconds. A job's page counts like a
run. Streams don't count against
`FERRY_MAX_CONNECTIONS`, so viewers can't crowd out webhooks.

One process only: the broker is in memory. If ferry ever runs several replicas, `ferry.live.LiveHub`
is the piece to back with an external pub/sub; the HTTP side stays as it is.

A run that ends without a record (nothing to plan in this inventory, an error, ferry restarted)
keeps its page, which says "No record was sealed" and why.

**Behind a proxy**: the stream must not be buffered or compressed, and the route must not time out
a long response. ferry sends `Cache-Control: no-transform` and `X-Accel-Buffering: no`; on Envoy
(Gateway) give the `/runs` route no request timeout (or a long one) and leave compression off for
`text/event-stream`. Browsers reconnect by themselves if a proxy cuts the stream, and resume from
the last event. If the proxy answers with an error, while ferry restarts for example, the page asks again
after 5 to 60 seconds.

## What a page holds

In this order:

0. **The bar** (pinned while you scroll): verdict, how long the run took, the sha256 with its
   verification, and the hosts that need a look.
1. **Header** (under "Run details", collapsed): run id, action, repository, change (linked), commit, inventory, limit (and the
   limit it ran with), tags, who triggered it, when, the result (verdict and ansible-playbook's exit
   code), trace id, job link, ferry version, and the record's **sha256** with its verification.
2. **Roll-up**: the class board, then the change-first report, the same as the full report a
   comment links to: verdict, classes, what was expected, **Unexpected** (each item open), every
   distinct change with its coverage (one collapsed row each, "Expand all" opens them), cohorts,
   hosts, task results by host, and the scope.
3. **Full output**: every task result of every host in run order (ok and skipped results included),
   each changed result with its **whole diff**, failed results with their message. One collapsible
   section per host; failed, unreachable, blocked and deferred hosts start open. Nothing is cut.
   Then the **raw events** (ferry's callback JSON lines) and the **raw ansible-playbook output**,
   both collapsed, both also downloadable as plain text (`events.jsonl`, `output.txt`).

An apply that skipped [deferred hosts](concepts.md#deferred-hosts) also gets a **Catch-up of
deferred hosts** section (`#catch-up`, between the roll-up and the full output): one line per
outcome as ferry catches those hosts up later (caught up, still deferred, superseded, …), with the
commit and a link to the catch-up's own plan or apply record. These lines live in a separate
append-only table, each sealed like a record; the run's own record and sha256 never change. A
catch-up's records say "Catch-up of" with a link back to the run.

Pages are rendered on the server from the stored record. Large runs work: the whole record is one
compressed row, and the browser only renders what you expand.

Everything is redacted as comments are: credential values and redaction patterns are masked,
diffs of `redact.sensitive_paths` are hidden (also in the raw stdout), and `no_log` results carry
no details.

## Integrity

- A record is one JSON document. Its sha256 is taken over the canonical bytes (sorted keys, compact,
  UTF-8). `GET /runs/<id>/record.json` serves exactly those bytes:
  `curl … /runs/<id>/record.json | sha256sum` gives the hash on the page.
- The store keeps the hash and a seal: an HMAC of `id:sha256` under a key derived from the webhook
  secret, which only the service holds.
- The comment's signed marker (the hidden last line) carries `{"audit": {"id", "sha256"}}`. The
  marker's MAC covers it, so the comment pins the record it links.
- Every page view recomputes the hash and checks the seal. A changed body shows **MISMATCH**; a
  body rewritten together with its hash shows **SEAL MISMATCH**. Either way the page answers 409.

Rotating the webhook secret changes the seal key: older records then show a seal mismatch while
their hash still verifies. Keep the old secret if you need to re-check old seals.

## Immutability

- The store only inserts. A second record with an existing id is refused.
- SQLite triggers abort every `UPDATE` and `DELETE` on the table.
- No route changes or removes a record; the audit listener answers only `GET`.
- Ids are ULIDs: time-ordered, 80 random bits, never reused.
- A job's page (`/runs/job/<id>`) is not a record: ferry rewrites it as the job goes, and no hash covers it.

A person with write access to the file can still drop the triggers. The hash, the seal and the
signed comment marker are what make such a change visible.

## The audit trail of a change

`GET /runs?repo=<owner/name>&pr=<number>` (also `change=` or `mr=`) lists every recorded run for a
change, newest first: plan, re-plans, apply. Each page links to it ("all runs for this change").

## Access

Audit pages show diffs of your infrastructure: never make them public. ferry doesn't run a login
itself. It trusts a **forward-auth proxy** in front of it:

| Setting | Default | Meaning |
|---|---|---|
| `FERRY_AUDIT_AUTH` | `header` | `header`: a request needs the user header (else 401). `off`: no check, local use only. |
| `FERRY_AUDIT_USER_HEADER` | `x-authentik-username` | Set by the proxy after login |
| `FERRY_AUDIT_GROUPS_HEADER` | `x-authentik-groups` | `\|`- or `,`-separated groups |
| `FERRY_AUDIT_GROUPS` | none | Comma-separated; when set, the groups header must name one (else 403) |
| `FERRY_AUDIT_PORT` | `0` | Serve `/runs` only on this port (plus `/healthz`); `0` serves it on the main port |

A header is only trustworthy if nothing but the proxy can reach the listener. Use
`FERRY_AUDIT_PORT`, route only the proxy to it, and keep the main port's public routes to
`/webhook` (and the run API).

Examples:

- **authentik** (proxy provider, forward auth, e.g. Envoy Gateway `extAuth` or Traefik
  `forwardAuth`): the defaults. Set `FERRY_AUDIT_GROUPS` to the authentik group(s) allowed.
- **GitHub org SSO** with oauth2-proxy (`--provider=github --github-org=<org> --github-team=…
  --set-xauthrequest`): `FERRY_AUDIT_USER_HEADER=x-forwarded-user`,
  `FERRY_AUDIT_GROUPS_HEADER=x-forwarded-groups`, `FERRY_AUDIT_GROUPS=<org>:<team>` if you
  restrict by team.
- **Any OIDC provider** with oauth2-proxy or an ingress OIDC filter: the same, with whatever header
  that proxy sets for the user and groups.

Each page view is logged with the reading user (`audit <id> read by <user>`).

Responses carry a strict Content-Security-Policy (scripts and connections only from ferry itself,
`/runs/live.js`; no inline script, no external loads), `no-store`, `noindex` and `no-referrer`. The
stream is behind the same access check as the pages.

## Storage and backups

`FERRY_AUDIT_DB` is its own SQLite file (WAL mode). Put it on the same persistent volume as
`FERRY_LOCK_DB` and back it up with that volume. It holds no tokens or passwords, only redacted run
output. It grows with every run (a compressed record is a few KB to a few MB) and ferry never
prunes it; that is the point. Archive and start a new file if it ever has to shrink.

### Drift record volume

Named-project service drift writes one audit record per enabled project/inventory pair per drift
job, including failed and busy/deferred checks. Discovery and the final metrics report do not add
records. Without named `playbooks`, drift recording is unchanged.

For `P` enabled project/inventory pairs and `D` drift jobs per day, drift adds `P × D` records/day.
Four projects bound to both of two inventories, checked hourly, add `4 × 2 × 24 = 192` records/day.
The shared newest-2,000 S3 index then covers about `2000 / 192 = 10.4` days before any other traffic;
with another 48 plan/apply records/day it covers `2000 / (192 + 48) = 8.3` days. The index is shared
across action types: older apply entries as well as drift/plan entries can leave it sooner. Their
S3 objects are not deleted; existing direct links still work. SQLite never prunes audit records,
so its stored history remains complete but grows by the same additional volume. Size and back up
the audit store accordingly; the index/retention policy is unchanged.

During an S3 outage, these reports also share the 50-record / 5 MiB pending spool. At eight drift
records/hour its count capacity fills in `50 / 8 = 6.25` hours before other traffic or the byte cap.
Overflow drops the oldest pending body regardless of action, including an unuploaded apply report;
this differs from removing an index entry for an object already stored in S3. The spool policy is
unchanged.

The service also keeps only 200 job-history rows, shared by drift, apply and operator jobs. Each
drift job adds one aggregate row plus one row per enabled project/inventory pair. Eight pairs checked
hourly add `(8 + 1) × 24 = 216` rows/day: the history covers only `200 / 216 × 24 = 22.2` hours
before any other traffic. Locked-inventory skip rows add traffic too. Apply/operator rows leave this
history sooner; the separate audit records follow their own storage rules above.

## When recording fails

The comment still goes out, with "🔒 **Audit:** _not recorded (reason)_", and its marker has no
`audit` entry. The run itself isn't affected.

## CI driver

The GitLab CI driver (`ferry plan|apply` in a pipeline) has no service to serve pages from and
records nothing; the GitLab upload / GitHub check run full report still works there.

## S3 audit adapter

`S3Audit(state, persist, clock).bind(database=..., key=...)` uses the restored
shared state database. `database` is a path or a function opening a fresh SQLite
connection; `persist()` must save that database before returning. Calls before
binding fail. This adapter is storage infrastructure; service wiring supplies
its lifecycle and result-comment handling.

`put(record)` returns `PutResult(id, sha256, stored)`. It can be unpacked as
`id, sha256` for identity compatibility, but callers **must inspect `stored`**:
false means the record is retained in shared state and the result comment must
say that the audit record is not stored yet. Do not later edit that comment;
the run page reports current storage status. `flush()` retries retained objects
and persists each confirmed transition. A fenced owner uses `deliver(record)`
to write only the sealed object, without changing or saving shared state.

The state index retains the newest 2,000 runs. Older runs still open by their
direct links, without being present in the index. Records are read from their
oldest surviving S3 version and checked with the same SHA-256/HMAC rules as
SQLite. Pages warn about multiple versions or a delete marker. Pending records
are limited to the newest 50 entries and 5 MiB together, including pending
follow-ups. Overflow drops the oldest pending entry, logs its run id, and leaves
a loss notice on its page while its index row remains. An entry larger than
5 MiB is not queued and does not evict other waiting entries. Follow-up loss
notices retain only the newest 500 entries.

Follow-ups use independently unique time-sortable object IDs rather than a state
counter, so old and new owners can deliver them without reusing a number. Their
entry timestamps control display order. Pending and dropped follow-up notices
appear on the parent run page.

The local disposable audit lab checks Ceph 20.2.4 and 19.2.3. A versioned 19.2.3
bucket accepts repeated create-only writes; the adapter uses the state module's
oldest-version protection rather than treating a PUT success as immutability.

Run puts are idempotent by record hash without in-memory receipts. Follow-up
receipts retain only the newest 200 hashes and result identities in memory;
a repeated note after eviction may be written twice, harmlessly. If the audit
store is unavailable, follow-up pages warn that other entries may be missing.

### S3 startup and late-result hooks

Call `adapter.permanence(metrics)` once at each start. It exports
`ferry_audit_object_lock` (1: lock with default retention; 0: lock or retention
absent; -1: unknown). Missing lock, missing retention and unavailable settings
produce distinct warning messages with setup guidance; none prevents startup.

`late_result(run_id)` returns only a remotely stored record verified with the
marker key, or `None`. It never substitutes a waiting local record. The block
reconciler must additionally check the exact run, job, inventory, commit, clean
outcome and positive evidence that Ansible ended by itself before releasing a
block. A timeout flag being false alone is not sufficient completion evidence.

### S3 job pages and local live output

The shared database uses #204's `live_jobs` shape and method names:
`live_job_begin`, `live_job_save`, `live_job_get`, `live_jobs_of`, and
`live_jobs_unended`. Page changes use `persist_later` (default: `persist`),
a non-raising change notification; production wiring must make it return at once
and save within about a second or with the next real save. These calls do not
confirm durability to a reader. The first comment containing a page link must
follow a real state save, so that snapshot contains the page. All open job pages
remain; only the newest 500 ended pages remain. Job numbers may be reused, so
`live_jobs_of` returns every matching page in newest-first order. On takeover,
load open pages and close each with the same words posted to the change; the
adapter never invents an outcome or posts on an earlier owner's behalf.

Live-run metadata also survives takeover. Event output lives in a separate
SQLite file beside the private state database, with matching file permissions.
Only the main state database is snapshotted; the `.live.sqlite3` working copy
must never be uploaded or restored with it. Event rows reject UPDATE but allow
DELETE for retention. A restored run without local output gets the notice
"The live output of this run isn't available: ferry was restarted on another
machine while it ran." Healthy local runs and finished records with their log
show no loss notice. Existing SQLite behavior is unchanged.

Completed live-stream replay expires with the corresponding metadata (newest
500 completed runs); open streams remain available. This avoids retaining every
completed run's output in memory or in the local working copy indefinitely.

Audit writers serialize with the audit write lock before calling persistence
or state transport. Persistence and state callbacks must not call audit writers
while holding their own locks. Page reads, page updates and local output I/O
never acquire the audit write lock; transactions commit before any persistence
callback. The deferred callback must only mark a snapshot pending.


## Audit storage with S3 state

S3 service mode records full reports through the S3 audit adapter, not a local
`FERRY_AUDIT_DB`. Its index and job/live-run metadata are part of the shared state
snapshot. Set `FERRY_AUDIT_URL` to link pages from comments; without it records
are still written, but no live job pages or public links are produced. Use the
usual audit authentication settings. A standby answers audit requests with 503,
just like other database-backed routes; route readers to the active owner.

Applies write two distinct immutable objects: compact execution evidence under
`runs/<dispatch-id>` before the completion snapshot, then the sealed full report
under `runs/<audit-id>` before its result comment. The compact object contains no
output and permits recovery before rendering the report. Plans write full audit
reports but never dispatch evidence or inventory blocks.

The shared index keeps the newest 2,000 reports; older direct links still read
S3. All open job pages and the newest 500 ended pages survive a takeover. Local
live output does not: each process uses a new private directory and the restored
page explicitly says when its old output is unavailable. The first public page
link follows a confirmed snapshot, not just a deferred metadata notification.

If the audit bucket is unavailable, bounded pending bodies are retained in shared
state and retried by the recovery worker. The original result comment explicitly
says the audit record is not stored yet and is never rewritten merely because a
retry succeeded. A failed shared-state save never acknowledges durability.
Pending adapter bodies are limited to 50 records / 5 MiB. The transport can retain
unresolved bodies separately; this is not a bound on total process memory.

At startup the advisory `ferry_audit_object_lock` gauge is 1 with object lock and
default retention, 0 when either is absent, and -1 if it cannot be read. Missing
protection emits a warning, never prevents startup. Put retention on a separate
audit bucket: the lease/state bucket must have versioning disabled. Reads choose
the oldest available run/follow-up version, verify its hash and seal, and warn of
additional versions or delete markers. See [S3 settings](configuration.md#s3-deployment-settings).
