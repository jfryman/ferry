# Service API compatibility

[Operator runs](run.md) · [Configuration](configuration.md)

`GET /jobs` may include `extra_vars`, a list of names verified against a named
project's default-branch allowlist. It never includes their values. Rows without
extra variables omit this optional field. Typed values are on the authenticated
job/audit pages and the change's plan comment; they must not contain secrets.
Extra-variable comment commands are service-only and do not extend `ferry run`
or its capability-negotiated API.

`GET /api/version` is unauthenticated and returns `{"api": 9, "version": "0.13.0",
"features": ["run.known_hosts", "run.limit_checked", "run.skip_tags", "run.ssh_key_types", "run.tags"],
"ssh_key_types": ["ecdsa-p384", "ed25519"]}`. Every `/api/` response, including errors, carries `Ferry-API: 9`.
`ssh_key_types` is present only with `run.ssh_key_types` (a service with OpenBao configured): the
SSH key types its CA signs, preferred first (`FERRY_OPENBAO_SSH_KEY_TYPES`). `ferry run` generates
the first one it knows; without the feature it generates ed25519, the only type older services accept.
The package version (a PEP 440 string, e.g. `0.6.0`, `0.6.0rc1`, `0.6.0.dev3`) and the API integer are independent; the CLI only checks that it is a short printable version string, never compares it. A service without this endpoint
(404) is API 1 with no features; its package version is unknown.

| API | Service versions | Features | Minimum CLI |
| --- | --- | --- | --- |
| 1 | 0.4.x–0.5.x | none advertised | 0.4.0 (base operator runs) |
| 2 | 0.6.0+ | `run.tags`; `serve.run_only` in run-only mode | 0.6.0 for capability negotiation; 0.4.0 for base operator runs |
| 3 | (no release; folded into 0.8.0) | API 2 features plus `run.skip_tags` | capability-aware CLI; skipping tags requires `run.skip_tags` |
| 4 | 0.8.0+ | API 3 features plus `run.limit_checked` | capability-aware CLI; checked limits require `run.limit_checked` |
| 5 | 0.9.0+ | API 4 features plus `run.known_hosts` | New CLI requires `run.known_hosts` for every operator run; upgrade service first |
| 6 | 0.13.0+ | API 5 features plus `run.ssh_key_types` (and the `ssh_key_types` field) | Any API 5 CLI; a CLI from 0.13.0 generates the advertised key type, older ones ed25519 |
| 7 | unreleased | API 6 features plus `run.ended` | Older clients accepted; failed finishes without `ended` quarantine the inventory |
| 8 | unreleased | API 7 plus `run.release` in run-only mode | Release CLI requires `run.release`; existing run clients remain accepted |
| 9 | unreleased | API 8 plus `run.release_code`; release requires `code` | New release CLI requires `run.release_code`; normal run clients remain accepted |

`run.ended` adds optional boolean `ended` to finish: true asserts Ansible was not stopped or killed
and its output was read to the end; after a task starts the callback final `stats` must be read.
False quarantines an apply, regardless of `ok`. Without it,
`ok=false` quarantines because completion is unknown; `ok=true` does not. The CLI sends it only
when advertised. An older executor without an explicit flag needs intact final stats; missing or
empty callback data is ambiguous and blocks. Upgrade service, executor and CLI together for accurate
stopped-run reporting.

Bump the API integer on **any request or response contract change**. New optional
capabilities also add a stable feature name to the single `ferry.api.FEATURES` registry.
Update this table in the same change. Reserved names are `run.tags`, `serve.run_only`
and `run.tag_guardrail`. `run.tags` is advertised in both service modes;
`serve.run_only` is advertised only with `FERRY_MODE=run-only`. The operator CLI uses the
same endpoints in either mode and needs no mode-specific requirement.
`run.tag_guardrail` remains absent until implemented.
Release versions follow
[the release process](../lode/practices.md#releasing).

Commands and flags declare requirements in `ferry.api.REQUIREMENTS`, mapping a
(command, argument attribute) pair to a feature and an upgrade/drop-flag remedy.
A `None` attribute declares a whole-command requirement. Operator runs read the
contract before git verification, identity commands, SSH key generation or Ansible.
The result is cached only for that invocation. Missing features refuse with a nonzero
exit, for example `service ferry 0.5.0 (API 1) lacks run.tags; upgrade the service or drop --tags`.
A higher API is not itself a refusal: advertised required features decide compatibility.
Unreachable or malformed discovery fails closed, including for a base operator run.

`ferry version [--service URL]` prints the CLI package version/API and the service
package version/API/features, or `service unreachable`. The service URL defaults to
`FERRY_SERVICE_URL`, then `https://ferry.example.com`. Discovery never sends credentials
and does not follow redirects.

## Request fields

Unknown top-level JSON request fields return 400 with `unknown field: <name>` after
identity verification. Existing field validation and authorization still apply.

| Endpoint | Accepted fields |
| --- | --- |
| `POST /api/runs` | `inventory`, `limit`, `mode`, `sha`, `reason`, `playbook`, `public_key`, `tags`, `skip_tags`, `limit_hosts`, `limit_inventory_path` |
| `POST /api/runs/<id>/lease` | none (`{}`); this is the heartbeat |
| `POST /api/runs/<id>/finish` | `ok`, `ended`, `counts`, `changed_hosts` |
| `GET /api/version` | no query fields |

`changed_hosts` remains accepted for existing CLI compatibility; it is not execution
attestation and is not retained. Finish `counts` accepts only the existing bounded
`hosts`, `changed_tasks`, `failed_tasks` totals. Unknown routes remain 404.
The webhook is a code-host payload, not an operator `/api/` endpoint.


API 3 adds optional `skip_tags` to starts and the exact `skip_tags` echo to the 201 response.
The CLI requires `run.skip_tags` whenever `--skip-tags` is used and independently confirms the
response before execution. The value follows `run.tags` validation and audit semantics.

`run.limit_checked` confirms character validation and recording of client-resolved `limit_hosts`.
The CLI resolves with the pinned local inventory before requesting credentials, requires this
feature with `--limit`, and checks the 201 echo of `limit_hosts` and `inventory_path` before execution.
`limit_hosts` is an optional sorted, unique list of 1–10000 bounded host names (256 characters each).
It requires `limit` and `limit_inventory_path`; the service compares that path to trusted config
before signing, refusing mismatches. Older clients may still omit it: resolution is client-asserted, not attestation.
Full host lists stay in the private `ferry.runs` log; `/jobs` adds only `limit_host_count` alongside
its existing `limit`. API 4 changes the start request and 201 response contracts, not package versions.


API 5 adds a required `known_hosts` field to the successful start response: exact trusted
UTF-8 file contents when `ssh.known_hosts` is configured, otherwise JSON null. Missing, empty
or invalid configured files refuse before signing. A new CLI requires `run.known_hosts` for
all runs, not just an optional flag: it cannot know whether the service has pins configured
before negotiation. Missing/malformed confirmation never launches Ansible. This is a response
contract change (not merely a config addition), so it bumps the API integer. Older CLIs may
ignore the field and do not enforce repository pins; upgrade both service and CLI to use it.

`POST /api/runs/release` accepts `inventory`, `code`, `reason` and optional boolean `unverified`.
It is authenticated with the same global and inventory identity rules as an operator apply,
returns `{"ok": true}`, and is unavailable in webhook mode. It never mints execution credentials.
