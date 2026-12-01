# Service API compatibility

[Operator runs](run.md) · [Configuration](configuration.md)

`GET /api/version` is unauthenticated and returns `{"api": 3, "version": "0.7.0",
"features": ["run.skip_tags", "run.tags"]}`. Every `/api/` response, including errors, carries `Ferry-API: 3`.
The package version (a PEP 440 string, e.g. `0.6.0`, `0.6.0rc1`, `0.6.0.dev3`) and the API integer are independent; the CLI only checks that it is a short printable version string, never compares it. A service without this endpoint
(404) is API 1 with no features; its package version is unknown.

| API | Service versions | Features | Minimum CLI |
| --- | --- | --- | --- |
| 1 | 0.4.x–0.5.x | none advertised | 0.4.0 (base operator runs) |
| 2 | 0.6.0+ | `run.tags`; `serve.run_only` in run-only mode | 0.6.0 for capability negotiation; 0.4.0 for base operator runs |
| 3 | next release | API 2 features plus `run.skip_tags` | capability-aware CLI; skipping tags requires `run.skip_tags` |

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
| `POST /api/runs` | `inventory`, `limit`, `mode`, `sha`, `reason`, `playbook`, `public_key`, `tags`, `skip_tags` |
| `POST /api/runs/<id>/lease` | none (`{}`); this is the heartbeat |
| `POST /api/runs/<id>/finish` | `ok`, `counts`, `changed_hosts` |
| `GET /api/version` | no query fields |

`changed_hosts` remains accepted for existing CLI compatibility; it is not execution
attestation and is not retained. Finish `counts` accepts only the existing bounded
`hosts`, `changed_tasks`, `failed_tasks` totals. Unknown routes remain 404.
The webhook is a code-host payload, not an operator `/api/` endpoint.


API 3 adds optional `skip_tags` to starts and the exact `skip_tags` echo to the 201 response.
The CLI requires `run.skip_tags` whenever `--skip-tags` is used and independently confirms the
response before execution. The value follows `run.tags` validation and audit semantics.
