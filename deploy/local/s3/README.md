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

`move-process-lab.py` moves a state into S3 and back with real processes: a released version works on the file,
this version works on S3, each applies the plan that the other one made. It leaves an old ferry running on
purpose, one with the owner lock and one from before it, and kills the commands at random moments.

```sh
PYTHONPATH=src python deploy/local/s3/move-process-lab.py --ceph-version v20.2.4
PYTHONPATH=src python deploy/local/s3/move-process-lab.py --endpoint http://127.0.0.1:8000   # a store that runs already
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
