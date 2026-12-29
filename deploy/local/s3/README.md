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
```

## Measured gateway behavior

| Ceph release | Accepted If-Match etag form | Conditions with versioning/object lock |
|---|---|---|
| 19.2.3 | bare | broken |
| 19.2.9 | quoted | working |
| 20.2.0 | bare | broken |
| 20.2.4 | bare and quoted | working |
| 20.2.6 | quoted | working |

These are measurements, not runtime version detection. A startup probe tries
quoted first and publishes a form only after correct/wrong-etag and save-metadata
checks. If a real save gets 409/412 while its previous etag remains current, the
client completely proves the other form on a throwaway key before retrying the
same save identity once. A failed proof leaves that save undecided; it does not
permit an unconditional write or start an apply. Repeated gateway changes can
prevent progress, but cannot remove the condition or grant ownership by themselves.

Keep **versioning disabled on the state bucket** to avoid unbounded snapshot
and lease version growth. This is an operating requirement, not a claim that a
versioned bucket always fails its probe. On newer releases it can pass and keep
working; the module reports conditional-write faults only when observed.
Audit runs may use a separate versioned/object-locked bucket. Reads select the
oldest version, including when a later version or delete marker hides it.
Object-lock/default-retention checks are advisory and never gate ownership.

The process lab checks three copies, SIGKILL, suspend beyond lease validity,
a gateway outage, late results, retained oldest-version reads, and live
versioning behavior. The client lab checks 24-writer races and lost replies.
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
