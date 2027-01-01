# Rehearsal with a real GitLab

`rehearse.py` takes two ferry images through an upgrade, a restart and the way back, with a disposable GitLab CE that sends
the hooks itself, and the state in S3 on a one-node Ceph. Run it before a release:

```sh
deploy/local/gitlab/rehearse.py ghcr.io/jfryman/ferry:v0.23.0 ghcr.io/jfryman/ferry:edge
```

It needs Docker or Podman with about 5 GB of free memory for the containers, git, openssl and Python 3.11 or newer.
It takes Docker when both are there; `LAB_RUNTIME=podman` changes that. The containers don't need DNS to find each other.

A run takes about 5 minutes once the images are there, and ends with 0 when every check passed. The processor is the host's,
so run it on amd64 to test the amd64 images. The first lines say which architecture ran.

**What it shows:** automatic plans from merge request hooks, commands from comments, approvals, commit statuses, a merge that
frees the lock, `scope: all` across a restart, a task filter, and an open plan on the way back to the old version.

**What it doesn't:** SSH to hosts (the two hosts are local connections), OpenBao, GitLab over TLS, GitLab CI, drift runs, extra
variables, and a kill during an apply.

**What it touches:** only containers, volumes and a network on this machine. Everything it makes is named `rehearsal-*` and removed at the end, also after
an error. Logs stay in a temporary directory. The containers can reach whatever the runtime lets them
reach; `--network NAME` puts them on a network that you made with `--subnet`, for example one that is closed towards yours.
With rootless Podman that can be `podman network create --internal --subnet 172.30.78.0/24 closed-net`: the published ports
still answer on 127.0.0.1. Podman has to have the images before, or pull them itself; the containers need no internet.
