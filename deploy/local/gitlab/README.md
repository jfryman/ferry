# Rehearsal with a real GitLab

`rehearse.py` takes two ferry images through an upgrade, a restart and the way back, with a disposable GitLab CE that sends
the hooks itself, and the state in S3 on a one-node Ceph. Run it before a release:

```sh
deploy/local/gitlab/rehearse.py ghcr.io/jfryman/ferry:v0.23.0 ghcr.io/jfryman/ferry:edge
```

It needs Docker or Podman with about 5 GB of free memory for the containers, git, openssl and Python 3.11 or newer.
It takes Docker when both are there; `LAB_RUNTIME=podman` changes that. The containers don't need DNS to find each other.

A run takes about 8 minutes once the images are there, and ends with 0 when every check passed. The processor is the host's,
so run it on amd64 to test the amd64 images. The first lines say which architecture ran, and the last ones have the result for
each issue. `--only 250 253` runs only these issues' steps.

**What it shows:** automatic plans from merge request hooks, commands from comments, approvals, commit statuses, a merge that
frees the lock, and for named projects:

| Issue | What |
|---|---|
| #250 | `/jobs` says `failed` for an apply that fails at the first of two projects, and `refused` when nothing ran |
| #253 | A drift run has a result for each project, the host's report has all of them, and `drift: false` takes one out |
| #254 | An apply after a restart uses exactly the planned extra variable; the old version doesn't apply such a plan |
| #255 | `scope: all` across a restart, a task filter, and an open plan on the way back to the old version |

To see that these checks can fail, give 0.23.0 as both images: `rehearse.py IMAGE_0.23.0 IMAGE_0.23.0 --only 250 253 254`.

**What it doesn't:** SSH to hosts (the two hosts are local connections), OpenBao, GitLab over TLS, GitLab CI, and a kill
during an apply.

**What it touches:** only containers, volumes and a network on this machine. Everything it makes is named `rehearsal-*` and
removed at the end, also after an error. Logs stay in a temporary directory.

**A network of your own:** the containers can reach whatever the runtime lets them reach. `--network NAME` puts them on a network
that you made with `--subnet`, for example one that is closed towards yours. With rootless Podman:

```sh
podman network create --internal --disable-dns --subnet 172.30.78.0/24 closed-net
```

The published ports still answer on 127.0.0.1, and the containers need no internet and no DNS. Without aardvark-dns on the host,
`--disable-dns` is necessary: Podman can't stop a container otherwise.
