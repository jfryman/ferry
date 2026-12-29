# Practices

- Every engine behavior change gets a test in `tests/test_engine.py` with `FakeVCS`/`FakeRunner`.
  GitLab API shape changes get one in `tests/test_gitlab.py` (`FakeGitLab` transport).
- Service intake changes get a test per backend: `tests/test_service.py` (GitHub) and
  `tests/test_gitlab_service.py` (GitLab, same shape: real git remote, fake API).
- The callback plugin is covered by a real `ansible-playbook` run (local connection); keep it.
- Never add a gate to apply without a matching refusal test (`test_apply_refusals`).
- Keep `VCSBackend` small; anything backend-specific is computed inside the backend
  (e.g. `blocked_reasons` from GitLab's `detailed_merge_status`).
- Local setup and tests: [Development](../README.md#development).
- **The local lab is the integration test.** `deploy/local/up.sh` stands up ferry serve + OpenBao
  (Nomad-style JWT, SSH CA, vault password) + an sshd host trusting the CA + a fake GitHub; walk the
  loop with `deploy/local/lab.sh` (guide: `deploy/local/README.md`). Re-run it after any change to
  the service, credentials or workspace code. It caught the cross-job SSH ControlPath leak (Nov 23).
  Under rootless podman the scripts use `deploy/local/podman-docker` (keep-id user namespaces); where
  a command's process tree is killed when it ends (agent sandboxes, some CI), export
  `CONTAINER_HOST` for a persistent `podman system service --time=0` first.

## Merging

- `main` takes squash merges of reviewed PRs; feature stacks land into their feature branch first
  (merge commits are fine there), with `python -m pytest -q` green after each merge and the local
  lab run once at the end. Delete merged branches.
- GitHub Actions `ci` (`.github/workflows/ci.yml`) runs the tests on Python 3.12 and 3.13 for every
  PR and push to `main`, and checks `ferry.__version__` against `pyproject.toml`.
- Public repo: no environment-specific hostnames, addresses or organization names in code, docs,
  commits or release notes.

## Releasing

Semver. A new feature or env var is a minor bump; fixes only are a patch.

1. In a PR: bump `version` in `pyproject.toml` and `__version__` in `src/ferry/__init__.py`, and add
   a `CHANGELOG.md` section (`## [X.Y.Z] - date`, Added/Security/Changed/Fixed, PR numbers, plus
   the compare link at the bottom). Merge it.
2. Tag the merge commit on `main` with an annotated tag: `git tag -a vX.Y.Z -m "ferry X.Y.Z"`, then
   `git push <github-remote> vX.Y.Z` (tagger: the maintainer's signing identity, as on earlier tags).
3. The `image` workflow checks that the tag matches `pyproject.toml`, then pushes
   `ghcr.io/jfryman/ferry:vX.Y.Z`, `X.Y` and `latest`.
4. `gh release create vX.Y.Z --title "ferry X.Y.Z" --notes-file <the changelog section>`.
5. Verify the image: `docker manifest inspect ghcr.io/jfryman/ferry:vX.Y.Z` lists linux/amd64
   and linux/arm64, and `docker pull` works anonymously. The signature: `gh attestation verify` as in
   docs/serve.md "Container image", with this tag as `--source-ref`.
6. The wheel: publishing the release (step 4) runs `release-assets`
   (`.github/workflows/release-assets.yml`). It builds the wheel and sdist from the tag, checks the
   version, and attaches them with `SHA256SUMS` to the release. Check that the release lists
   `ferry-X.Y.Z-py3-none-any.whl`. Consumers install that URL pinned by its sha256
   (`pip install --no-deps --require-hashes`), never from PyPI: an unrelated `ferry` lives there.
   Assets are never replaced. For a release without assets, run the workflow by hand with its tag.
7. Roll out dev first, then production (docs/operations.md "Upgrade"): bump the development
   instance, prove a plan and an apply on a change in its test repo, then bump production. Never
   bump both in one change. Which instances exist where is the deployment's own documentation, not
   this repo's.
8. The maintainer's internal GitLab copy is a read-only clone. It pulls `main` and tags from here on its
   own schedule so the maintainer's lode reader (lode-runner) can read this lode without leaving his
   network. Never push to it: a diverged copy is reset to GitHub.

## Image CI (`.github/workflows/image.yml`)

- buildx + QEMU, `linux/amd64,linux/arm64`, one multi-arch index, with SBOM and provenance
  attestations (`sbom: true`, `provenance: mode=max`).
- **Signed** by the job `sign` after each push (`actions/attest`, GitHub's keyless attestation, also stored in the
  registry). It signs the index digest; the SBOMs hang on it. A job of its own, so that a build step can't sign.
- Tags: `vX.Y.Z`, `X.Y`, `latest` on release tags; `edge` and `sha-<short>` on `main`. PRs that
  touch the image inputs build without pushing.
- OCI labels and annotations come from `docker/metadata-action`, and the `Dockerfile` carries
  `org.opencontainers.image.source`, which links the GHCR package to the repo.
- Pushes with `GITHUB_TOKEN` (`permissions: packages: write`). Every action is pinned by full commit
  SHA, with the version in a comment. Bump them deliberately.
- The service and `ferry executor` are the same image; only the command and the user differ.
- Secret scan: `.github/workflows/gitleaks.yml` (port of infra/ci-templates `templates/gitleaks.yml`) fails a PR or push to main on new secrets, values redacted. False positives get a described `[[allowlists]]` entry in `.gitleaks.toml` (never a line number); a real secret gets removed and rotated.
