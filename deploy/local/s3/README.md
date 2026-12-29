# S3 conditional-write labs

Both labs use a disposable, uniquely named local Ceph container. The default
image is `quay.io/ceph/ceph:v20.2.4`; select another with `--ceph-version`.
No existing cluster or credential files are used.

```sh
PYTHONPATH=src python deploy/local/s3-client-lab.py --ceph --ceph-version v20.2.4
PYTHONPATH=src python deploy/local/s3/state-process-lab.py --ceph-version v20.2.4
PYTHONPATH=src python deploy/local/s3/state-process-lab.py --ceph-version v19.2.3
PYTHONPATH=src python deploy/local/s3-client-lab.py --mutations
PYTHONPATH=src python deploy/local/s3/check-state-mutations.py
PYTHONPATH=src python deploy/local/s3/versioning-lab.py --ceph-version v20.2.4
PYTHONPATH=src python deploy/local/s3/versioning-lab.py --ceph-version v19.2.3
```

## Measured gateway behavior

| Ceph release | Accepted If-Match etag form | Conditions with versioning/object lock |
|---|---|---|
| 19.2.3 | bare | broken |
| 19.2.9 | bare and quoted | sequentially correct; simultaneous writers can all win |
| 20.2.0 | not measured | broken |
| 20.2.4 | bare and quoted | sequentially correct; simultaneous writers can all win |
| 20.2.6 | bare and quoted | sequentially correct; simultaneous writers can all win |

These are measurements, not runtime version detection. A startup probe tries
quoted first and publishes a form only after correct/wrong-etag and save-metadata
checks, then five eight-writer create races and five replacement races, each
requiring exactly one winner. If a real save gets 409/412 while its previous etag remains current, the
client completely proves the other form on a throwaway key before retrying the
same save identity once. A failed proof leaves that save undecided; it does not
permit an unconditional write or start an apply. Repeated gateway changes can
prevent progress, but cannot remove the condition or grant ownership by themselves.

The state module requires a bucket that **has never had versioning**: both
`enabled` and `suspended` are refused, including object-locked buckets. Only
`off` is accepted. Setup and the first ownership write require `s3:GetBucketVersioning`;
unreadable or denied configuration is a permanent setup refusal, not evidence
that versioning is off. An unreachable endpoint is separately retryable.
Audit runs may use a separate versioned/object-locked bucket. Reads select the
oldest version, including when a later version or delete marker hides it.
Object-lock/default-retention checks are advisory and never gate ownership.

An owner rechecks bucket versioning about every 60 seconds from renewal/start
checks, in a separate daemon so a hanging configuration read cannot delay lease
renewal. The first enabled or suspended answer permanently closes both start
gates for this process; later answers cannot reopen them. Existing work continues
and is saved as far as the store accepts it.
A failed check retains the last answer and logs once until a successful check.
At five minutes without a readable off answer, both start gates close until
a readable off answer returns. This freshness check does no configuration I/O;
a hanging query cannot delay it. One error records closure and one info records
freshness recovery.
`versioning_status` exposes the latest answer and `versioning_blocked` the
permanent runtime latch for service integration; `versioning_stale` exposes
the separate temporary freshness gate.

**Known limit:** versioning enabled under a running ferry can remain unnoticed
for about 60 seconds. If configuration reads keep failing or hang, new starts close no later than
five minutes after the last readable off answer, on the next guard check. The ferry credential
must not be allowed to change bucket versioning or object lock. Before detection,
simultaneous takeovers can create multiple apparent owners if admission relies
only on a pre-write versioning answer. Sequential "running" saves are not a
general remedy: a delayed takeover can overwrite another owner's confirmed save.
Setup and acquisition therefore require another off answer after their writes
and before ownership is published; a non-off or unreadable answer permanently
rejects that instance without releasing its lease. This relies on the store giving
its current setting; neither a probe nor a read-back proves that no request is still
under way. Keep administration of the state bucket separate from ferry's credentials.

**Known late-duplicate limit:** a timed-out duplicate of our own request may
still land after an administrator enables versioning, even after another
request with the same save id was confirmed and the post-check said off.
Ferry's key must not be able to change bucket versioning or object lock.
**A write that began before the switch isn't safe on 20.2.4:** its condition is checked
at the start, not against writes made after the switch, so it can land over them. Measured
with a PUT whose last 10 bytes came after the switch and two newer saves: 40 of 40 on
20.2.4, 0 of 40 on 20.2.6. ferry never got two owners from it, also with the switch between
any two steps of a takeover, but an owner's own repeated save can cover its later ones. The
owner notices at its next save and stops.

**Measured two-gateway visibility (20.2.4):** across 14 fresh-bucket switches
(10 normal; two each with the other gateway frozen through enable and held
another 5/15 seconds after acknowledgment), none of 144 reads begun after the
acknowledgment returned off. Normal first enabled replies completed 0.351–0.561 ms
after acknowledgment. A frozen gateway's first measured reply after resumption
was already enabled; freezing delayed enable acknowledgment by 26.7–29.8 seconds.
Off-era eight-writer races had one winner; enabled-era races had eight. This is
finite sampling, not a universal propagation bound: the experiment observed no
stale-off response and therefore did not measure conditional atomicity while
serving stale-off configuration. A frozen gateway serves no requests and may
process queued notifications immediately on resume; a serving gateway isolated
from notifications remains unmeasured.

**Measured suspension-transition limit (20.2.4):** after an object is written
while versioning is enabled, suspending the bucket can make both quoted and bare
`If-Match` reject its unchanged current etag with `412 PreconditionFailed`.
Fresh keys in the suspended bucket still pass the probe. Affected lease/state
saves remain uncertain and new-work gates stay closed; the module never repairs
this by an unconditional overwrite. Seeing `suspended` alone therefore does not
guarantee recovery of objects previously written with versioning enabled.

## Recover from enabled or suspended state-bucket versioning

Ferry cannot determine trustworthy recovery by itself: a rejected candidate's
late write may have overwritten a previously confirmed running apply or inventory
block with older state. Whether and how to recover is a person's decision.

1. Stop **every** ferry copy that uses the state bucket; do not copy live objects.
2. List `runs/` in the audit bucket and inspect older `state` versions using
   `ListObjectVersions`. For every apply since the last state you trust, inspect
   the hosts. A run without a result may still be running on a host.
3. Choose the newest state you trust through that manual reconciliation, then
   create a new bucket without ever enabling versioning or object lock. With any
   S3 client, copy trusted `lease`/`state`, plus `switches` if present, byte-for-byte.
4. Point ferry's state-bucket configuration at the new bucket and start it. An
   unreleased copied lease must be observed unchanged for its full 60 seconds
   before a new copy takes over; the next owner increments the epoch.

Expect inventories with an apply in doubt to require manual investigation; copying
objects alone does not establish safe recovery. Leave runs in the audit bucket untouched. Never repair a refused conditional
write with an unconditional overwrite of a live ownership object.

## Lab coverage

The versioning lab uses an existing `python:3.13-slim` image on the Ceph
container's network, not published ports. It reports plain-bucket ownership over
100 rounds, enabled/object-locked/suspended bucket refusals, and on 20.2.4 the
gate-bypassed experiment with 5–200 ms gaps between running saves.

The process lab checks three copies, SIGKILL, suspend beyond lease validity,
a gateway outage, late results, retained oldest-version reads, and live
versioning detection and stopped-copy migration to a new bucket, preserving rows,
epoch progression and audit records. The client lab checks 24-writer races and lost replies.
The deterministic models also change gateway forms at random scheduling steps.

## Service ownership and combined audit/block labs

```sh
PYTHONPATH=src python deploy/local/s3/serve-process-lab.py
PYTHONPATH=src python deploy/local/s3/serve-fault-lab.py
PYTHONPATH=src python deploy/local/s3/serve-audit-lab.py
```

These service labs use Ceph 20.2.4, real child service processes, real Ansible,
loopback HTTP and synthetic code-host responses. Each owns its uniquely named
container, temporary files and children, and cleans those resources on exit.
The fault lab includes a gateway which accepts connections without responding,
45/75-second interruptions at idle/before dispatch/while running, and suspended
owner takeover. Its webhook client redelivers an identical request after a
short admission 503 instead of assuming a terminal job row means the next
snapshot cannot temporarily close admission.

The combined audit lab checks a real timed-out apply, one sealed apply report
alongside its distinct compact dispatch evidence, quarantine across takeover,
job/report HTTP access from the successor, a synthetic human release with an
audit follow-up, and a clean late result from a fenced suspended owner clearing
the exact block. The synthetic account is not a route for agents to release real
inventory blocks. The lab does not enable or change any production retention,
credential or bucket settings.
## Interrupted initial setup

If `s3-init` wrote state but could not create the lease, a new instance refuses
with recovery instructions rather than overwriting existing state. Stop every
copy, verify the source database used for this never-owned installation, create
a new never-versioned bucket and rerun `s3-init` there. Do not remove or overwrite
objects to make setup pass; if the installation might ever have been owned, use
the trusted-state recovery procedure above instead. Snapshot input paths must
already exist; WAL databases are copied into a private rollback-journal snapshot
without changing the live database or its journal mode.

## Bounding unsaved audit memory

The caller owns its audit retry limit. When dropping an unsaved run or follow-up,
call `forget_record("runs/<id>")` or `forget_record("followups/<id>/<number>")`
to release the module's retained body and transport retry too. This never deletes
remote data; an already-sent unresolved create-only write may still land, without
replacing the oldest immutable result. Per-record locks are released after their
last current user or waiter, including successful writes.
