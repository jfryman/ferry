# Audit pages

`ferry serve` can keep a permanent, immutable record of every plan and apply it runs, and serve
each one as a page. The plan or apply comment links it ("🔒 **Audit:** `<url>/runs/<id>`"), so
the link alone is the audit record: what ran, on which commit, for whom, and every result.

What gets a record: every plan that ran Ansible and every apply that ran. Refusals and plans with
nothing to plan (no host in scope) run nothing and get no record; their comment says so.

Off by default. Turn it on with `FERRY_AUDIT_DB` and `FERRY_AUDIT_URL`
([configuration](configuration.md#audit-pages)).

## What a page holds

In this order:

1. **Header**: run id, action, repository, change (linked), commit, inventory, limit (and the
   limit it ran with), tags, who triggered it, when, the result (verdict and ansible-playbook's exit
   code), trace id, job link, ferry version, and the record's **sha256** with its verification.
2. **Roll-up**: the change-first report, the same as the full report a comment links to: verdict,
   classes, what was expected, **Unexpected**, every distinct change with its coverage, cohorts,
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

Responses carry a strict Content-Security-Policy (no scripts, no external loads), `no-store`,
`noindex` and `no-referrer`.

## Storage and backups

`FERRY_AUDIT_DB` is its own SQLite file (WAL mode). Put it on the same persistent volume as
`FERRY_LOCK_DB` and back it up with that volume. It holds no tokens or passwords, only redacted run
output. It grows with every run (a compressed record is a few KB to a few MB) and ferry never
prunes it; that is the point. Archive and start a new file if it ever has to shrink.

## When recording fails

The comment still goes out, with "🔒 **Audit:** _not recorded (reason)_", and its marker has no
`audit` entry. The run itself isn't affected.

## CI driver

The GitLab CI driver (`ferry plan|apply` in a pipeline) has no service to serve pages from and
records nothing; the GitLab upload / GitHub check run full report still works there.
